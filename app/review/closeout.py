from app.core import Fault, Reply, Unavailable, database, lookup
from app.desk.recovery import reconcile_pending_transfers
from app.desk.swap import settle_pending, swapped_receipts
from app.intake.calls import list_unfinished
from app.intake.queue import list_waiting
from app.intake.shift import close_admission, get_shift
from app.review.reports import bind_report_request, find_shift_report, seal_report, verify_report_request
from app.review.timeline import build_host_intervals
from app.switch.events import SwitchEvent


class MissingEvidence(Exception):
    pass


class ContradictoryEvidence(Exception):
    pass


def check_unfinished_calls(db, shift, active):
    if list_unfinished(db, shift) or list_waiting(db, shift) or active:
        raise Fault('unfinished_calls')
    if lookup(db, 'SELECT t.request FROM transfer_requests AS t JOIN transfer_receipts AS r USING (request) '
              'WHERE t.shift = ? AND r.outcome IS NULL LIMIT 1', shift):
        raise Fault('unresolved_transfer')
    if lookup(db, "SELECT swap FROM swaps WHERE shift = ? AND state = 'pending' LIMIT 1", shift):
        raise Fault('unresolved_swap')


def verify_swap_evidence(receipts, events):
    """Every settled swap must have both sides' openers and swap events on record."""
    by_seq = {event.seq: event for event in events}
    for receipt in receipts:
        for line in receipt['lines']:
            opener = by_seq.get(line['old_start_seq'])
            boundary = by_seq.get(line['new_start_seq'])
            if opener is None or boundary is None:
                raise MissingEvidence()
            if (opener.call != line['call'] or opener.target != line['from_tenure']
                    or opener.kind not in ('answer', 'handoff', 'swap')):
                raise ContradictoryEvidence()
            if (boundary.call != line['call'] or boundary.kind != 'swap'
                    or boundary.source != line['from_tenure']
                    or boundary.target != line['to_tenure']
                    or boundary.at != receipt['at']):
                raise ContradictoryEvidence()


def build_report(path, switch, shift, request):
    try:
        snapshot = switch('snapshot', shift=shift)
    except Unavailable:
        raise MissingEvidence() from None
    with database(path, write=True) as db:
        check_unfinished_calls(db, shift, snapshot['active'])
        receipts = swapped_receipts(db, shift)
        events = [SwitchEvent(**event) for event in snapshot['events']]
        verify_swap_evidence(receipts, events)
        intervals = build_host_intervals(events)
        report = seal_report(db, shift, request, intervals, receipts)
        close_admission(db, shift)
        return report


def close_shift(path, switch, shift, request):
    with database(path, write=True) as db:
        get_shift(db, shift)
        verify_report_request(db, shift, request)
        existing = find_shift_report(db, shift)
        if existing is not None:
            bind_report_request(db, shift, request)
            return existing
        if list_unfinished(db, shift) or list_waiting(db, shift):
            raise Fault('unfinished_calls')
    reconcile_pending_transfers(path, switch, shift)
    settle_pending(path, switch, shift)
    try:
        return build_report(path, switch, shift, request)
    except MissingEvidence:
        return Reply(202, {'shift': shift, 'request': request, 'status': 'evidence_pending'})
    except ContradictoryEvidence:
        raise Fault('contradictory_evidence') from None
