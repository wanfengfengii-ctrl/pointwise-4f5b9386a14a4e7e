import json
from dataclasses import asdict

from app.core import Fault, Unavailable, database, dump, lookup
from app.intake.calls import get_call
from app.intake.shift import require_open
from app.roster.seats import get_tenure

SCHEMA = '''
CREATE TABLE IF NOT EXISTS swaps (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, swap TEXT UNIQUE NOT NULL, shift TEXT NOT NULL,
    call_a TEXT NOT NULL, call_b TEXT NOT NULL,
    tenure_a INTEGER NOT NULL, tenure_b INTEGER NOT NULL,
    start_a INTEGER NOT NULL, start_b INTEGER NOT NULL,
    state TEXT NOT NULL, outcome TEXT
);
CREATE TABLE IF NOT EXISTS swap_votes (
    swap TEXT NOT NULL, tenure INTEGER NOT NULL, decision TEXT NOT NULL,
    PRIMARY KEY (swap, tenure)
);
CREATE TABLE IF NOT EXISTS swap_decisions (
    request TEXT PRIMARY KEY, swap TEXT NOT NULL, tenure INTEGER NOT NULL,
    decision TEXT NOT NULL
);
'''


def get_swap(db, swap):
    row = lookup(db, 'SELECT * FROM swaps WHERE swap = ?', swap)
    if row is None:
        raise Fault('unknown_swap', 404)
    return dict(row)


def view(row):
    lines = [{'call': row['call_a'], 'tenure': row['tenure_a'], 'start_seq': row['start_a']},
             {'call': row['call_b'], 'tenure': row['tenure_b'], 'start_seq': row['start_b']}]
    receipt = json.loads(row['outcome']) if row['outcome'] is not None else None
    return {'swap': row['swap'], 'status': row['state'], 'lines': lines, 'receipt': receipt}


def _reject(db, row, reason):
    receipt = {'swap': row['swap'], 'status': 'rejected', 'reason': reason}
    db.execute("UPDATE swaps SET state = 'rejected', outcome = ? WHERE swap = ?",
               (dump(receipt), row['swap']))
    return receipt


def _record_swapped(db, row, actual):
    if actual.get('swap') != row['swap'] or actual.get('status') != 'swapped':
        raise Fault('inconsistent_receipt')
    if not isinstance(actual.get('at'), int) or not isinstance(actual.get('lines'), list):
        raise Fault('inconsistent_receipt')
    by_call = {line.get('call'): line for line in actual['lines']}
    if set(by_call) != {row['call_a'], row['call_b']}:
        raise Fault('inconsistent_receipt')
    expected_tenures = {row['call_a']: row['tenure_b'], row['call_b']: row['tenure_a']}
    for call, tenure, start in ((row['call_a'], row['tenure_a'], row['start_a']),
                                (row['call_b'], row['tenure_b'], row['start_b'])):
        line = by_call[call]
        if line.get('from_tenure') != tenure or line.get('old_start_seq') != start:
            raise Fault('inconsistent_receipt')
        if line.get('to_tenure') != expected_tenures[call]:
            raise Fault('inconsistent_receipt')
        if not isinstance(line.get('new_start_seq'), int) or line['new_start_seq'] <= start:
            raise Fault('inconsistent_receipt')
    receipt = {'swap': actual['swap'], 'status': 'swapped', 'at': actual['at'],
               'lines': [{key: line[key] for key in ('call', 'from_tenure', 'to_tenure',
                                                     'old_start_seq', 'new_start_seq')}
                         for line in actual['lines']]}
    db.execute("UPDATE swaps SET state = 'swapped', outcome = ? WHERE swap = ?",
               (dump(receipt), row['swap']))
    return receipt


def _busy_for_call(db, call, shift):
    if lookup(db, 'SELECT consult FROM consultations WHERE shift = ? AND call = ? '
                  "AND state IN ('opening', 'offered', 'accepted')", shift, call):
        return True
    if lookup(db, 'SELECT t.request FROM transfer_requests AS t '
                  'JOIN transfer_receipts AS r USING (request) '
                  'WHERE t.call = ? AND r.outcome IS NULL', call):
        return True
    return False


def _intervals_valid(switch, row):
    for call, start in ((row['call_a'], row['start_a']), (row['call_b'], row['start_b'])):
        line = switch('connection', call=call)
        if (line is None or line.get('state') != 'live'
                or line.get('host_since_seq') != start):
            return False
    return True


def _settle_stale(path, switch, swap):
    """An open swap cannot survive an original interval ending; settle it now."""
    with database(path) as db:
        row = get_swap(db, swap)
    if row['state'] != 'pending':
        return view(row)
    try:
        if _intervals_valid(switch, row):
            return view(row)
        # The switch may already hold a durable outcome whose reply was lost.
        actual = switch('swap_outcome', swap=swap)
    except Unavailable:
        return view(row)
    if actual is not None and actual.get('status') == 'swapped':
        with database(path, write=True) as db:
            current = get_swap(db, swap)
            if current['state'] == 'pending':
                _record_swapped(db, current, actual)
            return view(get_swap(db, swap))
    with database(path, write=True) as db:
        current = get_swap(db, swap)
        if current['state'] == 'pending':
            _reject(db, current, 'original_interval_ended')
        return view(get_swap(db, swap))


def register(path, switch, swap, call_a, start_a, call_b, start_b):
    if call_a == call_b:
        raise Fault('invalid_swap_arguments', 400)
    with database(path) as db:
        old = lookup(db, 'SELECT * FROM swaps WHERE swap = ?', swap)
        if old is not None:
            if (old['call_a'], old['start_a'], old['call_b'], old['start_b']) != (
                    call_a, start_a, call_b, start_b):
                raise Fault('id_conflict')
            resumed = dict(old)
        else:
            resumed = None
            first = get_call(db, call_a)
            second = get_call(db, call_b)
            if first.shift != second.shift:
                raise Fault('wrong_shift')
            require_open(db, first.shift)
            if (_busy_for_call(db, call_a, first.shift)
                    or _busy_for_call(db, call_b, second.shift)):
                raise Fault('busy_consultation')
    if resumed is not None:
        try:
            return _settle_stale(path, switch, swap)
        except Unavailable:
            with database(path) as db:
                return view(get_swap(db, swap))
    line_a = switch('connection', call=call_a)
    line_b = switch('connection', call=call_b)
    if (line_a is None or line_b is None or line_a.get('state') != 'live'
            or line_b.get('state') != 'live'):
        raise Fault('no_original_line')
    if line_a.get('host_since_seq') != start_a or line_b.get('host_since_seq') != start_b:
        raise Fault('stale_interval')
    if line_a.get('phone') == line_b.get('phone') or line_a.get('tenure') == line_b.get('tenure'):
        raise Fault('invalid_swap_arguments', 400)
    with database(path, write=True) as db:
        old = lookup(db, 'SELECT * FROM swaps WHERE swap = ?', swap)
        if old is None:
            db.execute('INSERT INTO swaps (swap, shift, call_a, call_b, tenure_a, tenure_b, '
                       'start_a, start_b, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                       (swap, first.shift, call_a, call_b, line_a['tenure'], line_b['tenure'],
                        start_a, start_b, 'pending'))
            return view(get_swap(db, swap))
        if (old['call_a'], old['start_a'], old['call_b'], old['start_b']) != (
                call_a, start_a, call_b, start_b):
            raise Fault('id_conflict')
    try:
        return _settle_stale(path, switch, swap)
    except Unavailable:
        with database(path) as db:
            return view(get_swap(db, swap))


def swap_state(path, switch, swap):
    with database(path) as db:
        row = get_swap(db, swap)
    if row['state'] != 'pending':
        return view(row)
    try:
        actual = switch('swap_outcome', swap=swap)
    except Unavailable:
        return _settle_stale(path, switch, swap)
    if actual is None or actual.get('status') != 'swapped':
        return _settle_stale(path, switch, swap)
    with database(path, write=True) as db:
        current = get_swap(db, swap)
        if current['state'] == 'pending':
            _record_swapped(db, current, actual)
        return view(get_swap(db, swap))


def _commit(path, switch, swap):
    with database(path) as db:
        row = get_swap(db, swap)
        votes = {item['tenure'] for item in db.execute(
            "SELECT tenure FROM swap_votes WHERE swap = ? AND decision = 'accept'", (swap,))}
    if {row['tenure_a'], row['tenure_b']} - votes:
        return None
    try:
        actual = switch('swap', swap=swap, shift=row['shift'], call_a=row['call_a'],
                        start_a=row['start_a'], call_b=row['call_b'], start_b=row['start_b'])
    except Unavailable:
        return None
    except Fault as error:
        if error.code not in ('stale_interval', 'unfinished_lines', 'no_original_line',
                              'target_busy', 'busy_consultation'):
            raise
        with database(path, write=True) as db:
            current = get_swap(db, swap)
            if current['state'] == 'pending':
                _reject(db, current, 'original_interval_ended')
            return view(get_swap(db, swap))
    with database(path, write=True) as db:
        current = get_swap(db, swap)
        if current['state'] == 'pending':
            _record_swapped(db, current, actual)
        return view(get_swap(db, swap))


def decide(path, switch, swap, request, tenure, decision):
    if decision not in ('accept', 'reject'):
        raise Fault('invalid_decision', 400)
    with database(path) as db:
        row = get_swap(db, swap)
        replay = lookup(db, 'SELECT * FROM swap_decisions WHERE request = ?', request)
    if replay is not None:
        if (replay['swap'], replay['tenure'], replay['decision']) != (swap, tenure, decision):
            raise Fault('id_conflict')
        if row['state'] == 'pending':
            resumed = _commit(path, switch, swap)
            if resumed is not None:
                return resumed
            with database(path) as db:
                return view(get_swap(db, swap))
        return view(row)
    if tenure not in (row['tenure_a'], row['tenure_b']):
        with database(path) as db:
            get_tenure(db, tenure)
        raise Fault('wrong_participant')
    if row['state'] == 'swapped':
        raise Fault('swap_closed')
    if row['state'] == 'rejected':
        raise Fault('swap_closed')
    with database(path) as db:
        seat = get_tenure(db, tenure)
        if seat.state == 'off':
            raise Fault('not_on_duty')
        vote = lookup(db, 'SELECT decision FROM swap_votes WHERE swap = ? AND tenure = ?',
                      swap, tenure)
        if vote is not None:
            raise Fault('already_decided')
        db.execute('INSERT INTO swap_decisions VALUES (?, ?, ?, ?)', (request, swap, tenure, decision))
        db.execute('INSERT INTO swap_votes VALUES (?, ?, ?)', (swap, tenure, decision))
        if decision == 'reject':
            _reject(db, get_swap(db, swap), 'seat_rejected')
            return view(get_swap(db, swap))
    resumed = _commit(path, switch, swap)
    if resumed is not None:
        return resumed
    with database(path) as db:
        return view(get_swap(db, swap))


def pending_for_call(db, call):
    return lookup(db, "SELECT swap FROM swaps WHERE state = 'pending' "
                      'AND (call_a = ? OR call_b = ?)', call, call)


def swapped_receipts(db, shift):
    return [json.loads(row['outcome']) for row in db.execute(
        "SELECT outcome FROM swaps WHERE shift = ? AND state = 'swapped' ORDER BY seq", (shift,))]


def settle_pending(path, switch, shift):
    """Reject pending swaps whose original intervals can no longer both be valid."""
    with database(path) as db:
        pending = [get_swap(db, item['swap']) for item in db.execute(
            "SELECT swap FROM swaps WHERE shift = ? AND state = 'pending' ORDER BY seq", (shift,))]
    for row in pending:
        for call, start in ((row['call_a'], row['start_a']), (row['call_b'], row['start_b'])):
            line = switch('connection', call=call)
            if (line is None or line.get('state') != 'live'
                    or line.get('host_since_seq') != start):
                with database(path, write=True) as db:
                    current = get_swap(db, row['swap'])
                    if current['state'] == 'pending':
                        _reject(db, current, 'original_interval_ended')
                break
