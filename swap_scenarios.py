import argparse
from contextlib import ExitStack
from http.client import HTTPConnection
from importlib import import_module
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from urllib.parse import urlsplit

from app.__main__ import running
from app.core import Fault, JsonHandler, dump, http_server
from app.intake.service import serve_hotline
from app.switch.service import serve_switch


def request(origin, route, payload):
    url = urlsplit(origin)
    connection = HTTPConnection(url.hostname, url.port, timeout=10)
    try:
        connection.request("POST", "/" + route, dump(payload).encode(),
                           {"Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


class Relay(JsonHandler):
    def do_POST(self):
        try:
            payload = self.read_body()
        except Fault as error:
            self.send_body(error.status, {"error": error.code})
            return
        route = self.path.removeprefix("/")
        reply = request(self.server.target, route, payload)
        if self.server.filter is not None:
            reply = self.server.filter(route, payload, *reply)
        if reply is None:
            self.close_connection = True
        else:
            self.send_body(*reply)


class Session:
    def __enter__(self):
        with ExitStack() as stack:
            root = Path(stack.enter_context(TemporaryDirectory(prefix="hotline-swap-")))
            self.hotline = root / "hotline.sqlite3"
            self.switch = root / "switch.sqlite3"
            self.servers = stack.enter_context(ExitStack())
            self.restart()
            self.cleanup = stack.pop_all()
        return self

    def __exit__(self, *exc):
        return self.cleanup.__exit__(*exc)

    def restart(self):
        self.servers.close()
        self.actual = self.servers.enter_context(running(serve_switch(self.switch)))
        self.relay = http_server(0, Relay, {})
        self.relay.target = self.actual
        self.relay.filter = None
        relay_url = self.servers.enter_context(running(self.relay))
        self.url = self.servers.enter_context(running(serve_hotline(self.hotline, relay_url)))

    def api(self, route, expect=200, **payload):
        wanted = (expect,) if isinstance(expect, int) else expect
        status, body = request(self.url, route, payload)
        assert status in wanted, (route, payload, status, body, wanted)
        return body

    def lines(self):
        return {call: self.api("call_state", call=call)["connection"] for call in ("A", "B")}

    def exit(self, call, **options):
        return self.api("exit", call=call, **options)

    def hangup(self, call):
        return self.exit(call, action="end-" + call, role="caller", caller="caller-" + call)

    def register(self, swap, lines):
        return self.api("swap", expect=202, swap=swap, call_a="A", call_b="B",
                        start_a=lines["A"]["host_since_seq"], start_b=lines["B"]["host_since_seq"])

    def vote(self, swap, tenure, expect=(200, 202), decision="accept"):
        return self.api("swap_decision", expect=expect, swap=swap, request=f"{swap}-{tenure}",
                        tenure=tenure, decision=decision)

    def approval(self, swap, tenure):
        deadline = monotonic() + 8
        while True:
            result = self.vote(swap, tenure)
            if result["status"] != "pending":
                return result
            if monotonic() >= deadline:
                raise AssertionError(("swap still pending", swap, result))
            sleep(0.05)

    def close(self, expect=200):
        return self.api("close_shift", expect=expect, shift="night", request="close")


def stage(session):
    session.api("open", shift="night", at=0)
    for n in (1, 2):
        session.api("duty", shift="night", seat=f"S{n}", action="on", host=f"Host {n}", phone=f"P{n}")
    session.api("clock", at=2)
    for call in ("A", "B"):
        session.api("incoming", shift="night", call=call, caller="caller-" + call, at=2)
    return session.lines()


def verify_v1():
    with Session() as session:
        original = stage(session)
        assert [original[c]["phone"] for c in ("A", "B")] == ["P1", "P2"]
        session.api("consult", expect=409, call="A", consult="busy", target=original["B"]["tenure"])
        session.api("clock", at=8)
        session.hangup("A")
        session.hangup("B")
        report = session.close()
        assert report["totals"] == {"calls": 2, "intervals": 2, "seconds": 12}, report
        session.restart()
        assert session.api("report", report=report["report"]) == report
        print(dump(report))


def exchange_pair(session, swap, before):
    registered = session.register(swap, before)
    assert registered["status"] == "pending"
    assert session.vote(swap, before["A"]["tenure"], expect=202)["status"] == "pending"
    for _ in range(2):
        pending = session.api("swap_state", expect=202, swap=swap)
        assert pending["status"] == "pending" and pending["receipt"] is None
    assert session.lines() == before
    return before["B"]["tenure"]


def assert_swap(before, after):
    for call, other in (("A", "B"), ("B", "A")):
        assert after[call]["state"] == "live"
        assert after[call]["answer_seq"] == before[call]["answer_seq"]
        assert after[call]["host_since_seq"] > before[call]["host_since_seq"]
        assert after[call]["tenure"] == before[other]["tenure"]
        assert after[call]["phone"] == before[other]["phone"]


def leg_facts(lines):
    keys = ("call", "from_tenure", "to_tenure", "old_start_seq", "new_start_seq")
    return sorted(tuple(leg[key] for key in keys) for leg in lines)


def assert_report(report, receipts, expected):
    assert report["totals"] == {"calls": 2, "intervals": len(expected), "seconds": 12}, report
    fields = ("call", "host_tenure", "start_at", "end_at")
    actual = sorted(tuple(interval[key] for key in fields) for interval in report["intervals"])
    assert actual == sorted(expected), actual
    groups = {group["swap"]: group for group in report["swaps"]}
    assert len(groups) == len(report["swaps"]) == len(receipts)
    index = {(item["call"], item["start_seq"]): item for item in report["intervals"]}
    for receipt in receipts:
        group = groups[receipt["swap"]]
        assert group["at"] == receipt["at"] == 5
        assert leg_facts(group["lines"]) == leg_facts(receipt["lines"])
        assert sorted(leg["call"] for leg in group["lines"]) == ["A", "B"]
        for leg in group["lines"]:
            earlier = index[leg["call"], leg["old_start_seq"]]
            later = index[leg["call"], leg["new_start_seq"]]
            assert earlier["host_tenure"] == leg["from_tenure"]
            assert later["host_tenure"] == leg["to_tenure"]
            assert earlier["end_at"] == later["start_at"] == group["at"]


def verify_swap():
    with Session() as session:
        original = stage(session)
        session.api("clock", at=5)
        last = exchange_pair(session, "X", original)
        session.api("incoming", shift="night", call="C", caller="caller-C", at=5)
        result = session.approval("X", last)
        assert result["status"] == "swapped", result
        swapped = session.lines()
        assert_swap(original, swapped)
        assert session.api("call_state", call="C")["connection"] is None
        session.hangup("C")
        session.api("clock", at=8)
        session.hangup("B")
        assert session.api("call_state", call="A")["connection"] == swapped["A"]
        session.hangup("A")
        a, b = (original[c]["tenure"] for c in ("A", "B"))
        report = session.close()
        assert_report(report, [result["receipt"]], [("A", a, 2, 5), ("A", b, 5, 8),
                                                      ("B", b, 2, 5), ("B", a, 5, 8)])
        print(dump(report))
    with Session() as session:
        original = stage(session)
        session.api("clock", at=5)
        last = exchange_pair(session, "X", original)
        session.hangup("B")
        result = session.approval("X", last)
        assert result["status"] == "rejected", result
        assert session.api("call_state", call="A")["connection"] == original["A"]
        session.api("clock", at=8)
        session.hangup("A")
        report = session.close()
        assert report["totals"] == {"calls": 2, "intervals": 2, "seconds": 9}, report
        assert not report.get("swaps"), report
        print(dump(report))


def verify_recovery(evidence_factory=None):
    with Session() as session:
        original = stage(session)
        session.api("clock", at=5)
        last = exchange_pair(session, "X", original)
        dropped = Event()

        def cut_after_effect(route, payload, status, body):
            if not dropped.is_set():
                observed = {call: request(session.actual, "connection", {"call": call})[1]
                            for call in ("A", "B")}
                if all(observed[call]["phone"] != original[call]["phone"] for call in observed):
                    dropped.set()
                    return None
            return status, body

        session.relay.filter = cut_after_effect
        session.vote("X", last)
        deadline = monotonic() + 8
        while not dropped.wait(0.1):
            if monotonic() >= deadline:
                raise AssertionError("No switch reply was cut after the observed effect")
            session.vote("X", last)
        swapped = session.lines()
        assert_swap(original, swapped)
        session.restart()
        seen = session.api("swap_state", expect=(200, 202), swap="X")
        first = session.approval("X", last)
        assert first["status"] == "swapped", first
        if seen["receipt"] is not None:
            assert seen["receipt"] == first["receipt"]
        assert session.lines() == swapped
        session.vote("X", last, expect=409, decision="reject")
        second = session.approval("Y", exchange_pair(session, "Y", swapped))
        assert second["status"] == "swapped", second
        returned = session.lines()
        assert_swap(swapped, returned)
        session.api("clock", at=8)
        a, b = (original[c]["tenure"] for c in ("A", "B"))
        session.exit("A", expect=409, action="stale-A", role="host", tenure=a,
                     start_seq=original["A"]["host_since_seq"])
        assert session.lines() == returned
        current_exit = {"action": "host-A", "role": "host", "tenure": a,
                        "start_seq": returned["A"]["host_since_seq"]}
        ended = session.exit("A", **current_exit)
        assert ended["effect"] == "call_ended"
        assert session.exit("A", **current_exit) == ended
        session.hangup("B")
        receipts = [first["receipt"], second["receipt"]]
        if evidence_factory is not None:
            for case, status in (("missing", 202), ("contradictory", 409)):
                session.relay.filter = evidence_factory(case, receipts)
                session.close(expect=status)
                session.api("report", expect=404, report="report:night")
            session.relay.filter = None
        report = session.close()
        assert_report(report, receipts, [("A", a, 2, 5), ("A", b, 5, 5), ("A", a, 5, 8),
                                         ("B", b, 2, 5), ("B", a, 5, 5), ("B", b, 5, 8)])
        session.restart()
        assert session.exit("A", **current_exit) == ended
        assert session.close() == report
        print(dump(report))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("v1", "feature"))
    parser.add_argument("--evidence-hook", metavar="MODULE:FUNCTION")
    args = parser.parse_args()
    if args.mode == "v1":
        verify_v1()
        return
    factory = None
    if args.evidence_hook:
        module, function = args.evidence_hook.split(":", 1)
        factory = getattr(import_module(module), function)
    verify_swap()
    verify_recovery(factory)


if __name__ == "__main__":
    main()
