import json
from dataclasses import asdict, dataclass

from app.core import Fault, dump, lookup
from app.review.durations import interval_seconds, summarize_durations

SCHEMA = '''
CREATE TABLE IF NOT EXISTS shift_reports (
    report TEXT PRIMARY KEY, shift TEXT UNIQUE NOT NULL REFERENCES shifts(shift), body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS report_requests (
    request TEXT PRIMARY KEY, shift TEXT NOT NULL REFERENCES shift_reports(shift)
);
'''


@dataclass(frozen=True)
class ShiftReport:
    report: str
    shift: str
    request: str
    totals: dict
    intervals: list
    swaps: list | None = None


def _read_report(row):
    if row is None:
        return None
    body = json.loads(row['body'])
    if body.get('swaps') is None:
        body.pop('swaps', None)
    return ShiftReport(**body)


def find_shift_report(db, shift):
    return _read_report(lookup(db, 'SELECT body FROM shift_reports WHERE shift = ?', shift))


def get_report(db, report):
    found = _read_report(lookup(db, 'SELECT body FROM shift_reports WHERE report = ?', report))
    if found is None:
        raise Fault('unknown_report', 404)
    return found


def stored_body(report):
    body = asdict(report)
    return {key: value for key, value in body.items() if value is not None}


def public(report):
    return stored_body(report)


def verify_report_request(db, shift, request):
    old = lookup(db, 'SELECT shift FROM report_requests WHERE request = ?', request)
    if old is not None and old['shift'] != shift:
        raise Fault('id_conflict')


def bind_report_request(db, shift, request):
    verify_report_request(db, shift, request)
    db.execute('INSERT INTO report_requests VALUES (?, ?) ON CONFLICT(request) DO NOTHING', (request, shift))


def seal_report(db, shift, request, intervals, swaps=None):
    verify_report_request(db, shift, request)
    report = find_shift_report(db, shift)
    if report is None:
        totals = asdict(summarize_durations(intervals))
        segments = [{**asdict(interval), 'seconds': interval_seconds(interval)} for interval in intervals]
        report = ShiftReport(f'report:{shift}', shift, request, totals, segments)
        body = stored_body(report)
        if swaps:
            body['swaps'] = swaps
        report = ShiftReport(**body)
        db.execute('INSERT INTO shift_reports VALUES (?, ?, ?)', (report.report, shift, dump(body)))
    bind_report_request(db, shift, request)
    return report
