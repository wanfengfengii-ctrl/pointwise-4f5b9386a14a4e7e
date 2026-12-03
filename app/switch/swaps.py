import json
from dataclasses import asdict, dataclass

from app.core import Fault, dump, lookup
from app.switch.connections import get_connection, move_host
from app.switch.events import append_switch_event

SCHEMA = '''
CREATE TABLE IF NOT EXISTS swaps (
    swap TEXT PRIMARY KEY, params TEXT NOT NULL, outcome TEXT NOT NULL
);
'''


@dataclass(frozen=True)
class SwapLine:
    call: str
    from_tenure: int
    to_tenure: int
    old_start_seq: int
    new_start_seq: int


@dataclass(frozen=True)
class SwapOutcome:
    swap: str
    status: str
    at: int
    reason: str | None
    lines: list


def host_since_seq(db, call):
    """Event sequence that opened this call's current host interval."""
    row = lookup(db, "SELECT seq FROM events WHERE call = ? AND kind IN ('answer', 'handoff', 'swap') "
                      'ORDER BY seq DESC LIMIT 1', call)
    return None if row is None else row['seq']


def get_swap_outcome(db, swap):
    row = lookup(db, 'SELECT outcome FROM swaps WHERE swap = ?', swap)
    return SwapOutcome(**json.loads(row['outcome'])) if row is not None else None


def _busy(db, call_a, call_b, outgoing):
    for call in (call_a, call_b):
        if lookup(db, 'SELECT consult FROM private_legs WHERE call = ? '
                      "AND state IN ('offered', 'accepted')", call):
            return True
    if lookup(db, 'SELECT consult FROM private_legs WHERE target IN (?, ?) '
                  "AND state IN ('offered', 'accepted')", *outgoing):
        return True
    return False


def perform_swap(db, swap, shift, call_a, start_a, call_b, start_b):
    params = dump([shift, call_a, start_a, call_b, start_b])
    old = lookup(db, 'SELECT * FROM swaps WHERE swap = ?', swap)
    if old is not None:
        if old['params'] != params:
            raise Fault('id_conflict')
        return SwapOutcome(**json.loads(old['outcome']))
    line_a = get_connection(db, call_a)
    line_b = get_connection(db, call_b)
    if (line_a is None or line_b is None or line_a.state != 'live' or line_b.state != 'live'
            or line_a.shift != shift or line_b.shift != shift):
        raise Fault('unfinished_lines')
    if line_a.phone == line_b.phone or line_a.tenure == line_b.tenure:
        raise Fault('invalid_swap_arguments', 400)
    if (host_since_seq(db, call_a), host_since_seq(db, call_b)) != (start_a, start_b):
        raise Fault('stale_interval')
    outgoing = (line_a.tenure, line_b.tenure)
    incoming = (line_b.tenure, line_a.tenure)
    if _busy(db, call_a, call_b, outgoing):
        raise Fault('busy_consultation')
    if lookup(db, "SELECT call FROM connections WHERE tenure IN (?, ?) AND state = 'live' "
                  'AND call NOT IN (?, ?)', incoming[0], incoming[1], call_a, call_b):
        raise Fault('target_busy')
    lines = []
    at = None
    # Both live phones are held; clear them in one step so they can trade places.
    db.execute('UPDATE connections SET phone = NULL WHERE call IN (?, ?)', (call_a, call_b))
    for call, start, new_tenure, new_phone in ((call_a, start_a, line_b.tenure, line_b.phone),
                                               (call_b, start_b, line_a.tenure, line_a.phone)):
        line = get_connection(db, call)
        seq = append_switch_event(db, shift, call, 'swap', source=line.tenure,
                                  target=new_tenure, consult=line.consult)
        at = lookup(db, 'SELECT at FROM events WHERE seq = ?', seq)['at']
        move_host(db, line, new_tenure, new_phone, line.consult)
        lines.append(SwapLine(call, line.tenure, new_tenure, start, seq))
    outcome = SwapOutcome(swap, 'swapped', at, None, lines)
    db.execute('INSERT INTO swaps VALUES (?, ?, ?)', (swap, params, dump(asdict(outcome))))
    return outcome
