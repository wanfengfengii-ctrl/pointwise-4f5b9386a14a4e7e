import unittest

from tests.support import HotlineCase


class SwapCase(HotlineCase):
    def stage(self):
        first = self.seat('S1')
        second = self.seat('S2', phone='Phone S2')
        self.clock(2)
        self.incoming('A', 2)
        self.incoming('B', 2)
        return first, second

    def lines(self, calls=('A', 'B')):
        return {call: self.line(call) for call in calls}

    def register(self, swap, lines=None):
        lines = lines or self.lines()
        return self.api('swap', swap=swap, call_a='A', start_a=lines['A']['host_since_seq'],
                        call_b='B', start_b=lines['B']['host_since_seq'])

    def vote(self, swap, tenure, decision='accept'):
        return self.api('swap_decision', swap=swap, request=f'{swap}-{tenure}',
                        tenure=tenure, decision=decision)

    def assert_exchanged(self, before, after):
        for call, other in (('A', 'B'), ('B', 'A')):
            self.assertEqual(after[call]['state'], 'live')
            self.assertEqual(after[call]['answer_seq'], before[call]['answer_seq'])
            self.assertEqual(after[call]['tenure'], before[other]['tenure'])
            self.assertEqual(after[call]['phone'], before[other]['phone'])
            self.assertGreater(after[call]['host_since_seq'], before[call]['answer_seq'])

    def settle_pair(self):
        before = self.lines()
        self.register('X', before)
        self.vote('X', before['A']['tenure'])
        self.vote('X', before['B']['tenure'])
        return before, self.lines()


class TestSwap(SwapCase):
    def setUp(self):
        super().setUp()
        self.open_shift()

    def test_both_agree_exchanges(self):
        first, second = self.stage()
        self.clock(5)
        before = self.lines()
        pending = self.register('X', before)
        self.assertEqual((pending['status'], pending['receipt']), ('pending', None))
        self.assertEqual(self.vote('X', first)['status'], 'pending')
        self.assertEqual(self.lines(), before)
        self.assertEqual(self.api('swap_state', swap='X')['status'], 'pending')
        done = self.vote('X', second)
        self.assertEqual(done['status'], 'swapped')
        receipt = done['receipt']
        self.assertEqual(receipt['at'], 5)
        after = self.lines()
        self.assert_exchanged(before, after)
        self.assertEqual(self.vote('X', second)['receipt'], receipt)
        self.fails('swap_closed', 'swap_decision', swap='X', request='X-late', tenure=first,
                   decision='accept')

    def test_reject_keeps_lines(self):
        first, second = self.stage()
        self.clock(5)
        before = self.lines()
        self.register('X', before)
        self.vote('X', first)
        result = self.vote('X', second, 'reject')
        self.assertEqual((result['status'], result['receipt']['reason']), ('rejected', 'seat_rejected'))
        self.assertEqual(self.lines(), before)
        self.assertEqual(self.api('swap_state', swap='X')['status'], 'rejected')

    def test_interval_ending_stops_swap(self):
        first, second = self.stage()
        self.clock(5)
        before = self.lines()
        self.register('X', before)
        self.vote('X', first)
        self.caller_exit('B')
        result = self.vote('X', second)
        self.assertEqual(result['status'], 'rejected')
        self.assertEqual(result['receipt']['reason'], 'original_interval_ended')
        self.assertEqual(self.line('A'), before['A'])
        self.clock(8)
        self.caller_exit('A')
        report = self.seal()
        self.assertNotIn('swaps', report)
        self.assertEqual(report['totals'], {'calls': 2, 'intervals': 2, 'seconds': 9})

    def test_pending_blocks_consult_and_transfer(self):
        first, second = self.stage()
        spare = self.seat('S3', phone='Phone S3')
        self.clock(5)
        self.register('X')
        self.fails('swap_pending', 'consult', call='A', consult='C1', target=spare)
        self.fails('swap_pending', 'transfer', call='A', consult='C1', request='R1')
        ended = self.api('exit', call='A', action='end-A', role='caller', caller='caller-A')
        self.assertEqual(ended['effect'], 'call_ended')

    def test_register_needs_clean_answered_lines(self):
        first, second = self.stage()
        self.clock(5)
        self.fails('stale_interval', 'swap', swap='X', call_a='A', start_a=99,
                   call_b='B', start_b=self.line('B')['host_since_seq'])
        self.caller_exit('A')
        self.fails('no_original_line', 'swap', swap='X', call_a='A', start_a=99,
                   call_b='B', start_b=self.line('B')['host_since_seq'])
        self.assertEqual(self.fails('unknown_swap', 'swap_state', swap='nope'), 404)
        self.assertEqual(self.fails('unknown_call', 'swap', swap='Z', call_a='nope', start_a=1,
                                    call_b='B', start_b=self.line('B')['host_since_seq']), 404)

    def test_consult_on_either_line_blocks_registration(self):
        first, second = self.stage()
        spare = self.seat('S3', phone='Phone S3')
        self.clock(5)
        self.start_consult(spare, call='A')
        self.fails('busy_consultation', 'swap', swap='X', call_a='A',
                   start_a=self.line('A')['host_since_seq'],
                   call_b='B', start_b=self.line('B')['host_since_seq'])
        self.api('decision', consult='C1', target=spare, decision='withdraw')
        self.start_consult(spare, call='B', consult='C2')
        self.fails('busy_consultation', 'swap', swap='Y', call_a='A',
                   start_a=self.line('A')['host_since_seq'],
                   call_b='B', start_b=self.line('B')['host_since_seq'])

    def test_exit_requires_current_interval_after_swap(self):
        first, second = self.stage()
        self.clock(5)
        original, swapped = self.settle_pair()
        self.fails('stale_host_interval', 'exit', call='A', action='old', role='host',
                   tenure=first, start_seq=original['A']['host_since_seq'])
        self.register('Y', swapped)
        self.vote('Y', second)
        self.vote('Y', first)
        returned = self.lines()
        self.assert_exchanged(swapped, returned)
        self.fails('stale_host_interval', 'exit', call='A', action='old', role='host',
                   tenure=first, start_seq=original['A']['host_since_seq'])
        self.fails('stale_host_interval', 'exit', call='A', action='pre', role='host',
                   tenure=second, start_seq=swapped['A']['host_since_seq'])
        params = dict(call='A', action='new', role='host', tenure=first,
                      start_seq=returned['A']['host_since_seq'])
        ended = self.api('exit', **params)
        self.assertEqual(ended['effect'], 'call_ended')
        self.assertEqual(self.api('exit', **params), ended)
        self.clock(8)
        self.caller_exit('B')
        report = self.seal()
        self.assertEqual(len(report['swaps']), 2)
        self.assertEqual([item['seconds'] for item in report['intervals']], [3, 3, 0, 0, 0, 3])
        self.assertEqual(report['totals'], {'calls': 2, 'intervals': 6, 'seconds': 9})

    def test_plain_calls_still_end_and_report(self):
        first, second = self.stage()
        self.clock(5)
        self.assertEqual(self.caller_exit('A')['effect'], 'call_ended')
        self.caller_exit('B')
        report = self.seal()
        self.assertNotIn('swaps', report)
        self.assertEqual([item['seconds'] for item in report['intervals']], [3, 3])


    def test_query_settles_ended_interval(self):
        first, second = self.stage()
        self.clock(5)
        before = self.lines()
        self.register('X', before)
        self.vote('X', first)
        self.caller_exit('B')
        result = self.api('swap_state', swap='X')
        self.assertEqual(result['status'], 'rejected')
        self.assertEqual(result['receipt']['reason'], 'original_interval_ended')
        self.assertEqual(self.api('swap_state', swap='X'), result)
        self.assertEqual(self.lines(('A',))['A'], before['A'])

    def test_close_settles_pending_without_swap(self):
        first, second = self.stage()
        self.clock(5)
        before = self.lines()
        self.register('X', before)
        self.vote('X', first)
        self.caller_exit('A')
        self.caller_exit('B')
        report = self.seal()
        self.assertNotIn('swaps', report)
        self.assertEqual(report['totals'], {'calls': 2, 'intervals': 2, 'seconds': 6})
        entry = self.api('swap_state', swap='X')
        self.assertEqual(entry['status'], 'rejected')

    def test_close_with_live_pending_swap_blocks(self):
        first, second = self.stage()
        self.clock(5)
        self.register('X')
        self.fails('unfinished_calls', 'close_shift', shift='night', request='close')
        self.api('swap_decision', swap='X', request='x-a', tenure=first, decision='reject')
        self.caller_exit('A')
        self.caller_exit('B')
        self.assertEqual(self.seal()['totals']['intervals'], 2)


class TestSwapRecovery(SwapCase):
    def setUp(self):
        super().setUp()
        self.open_shift()

    def test_lost_reply_replays_once(self):
        first, second = self.stage()
        self.clock(5)
        before = self.lines()
        self.relay.install('swap', 'after', drop=True)
        self.register('X', before)
        self.vote('X', first)
        gated = self.relay.get('swap', 'after')
        self.assertEqual(self.vote('X', second)['status'], 'pending')
        self.assertEqual(gated.value['status'], 'swapped')
        self.relay.remove('swap', 'after')
        self.assert_exchanged(before, self.lines())
        self.restart_desk()
        resolved = self.api('swap_state', swap='X')
        self.assertEqual(resolved['status'], 'swapped')
        self.assertEqual(self.vote('X', second)['receipt'], resolved['receipt'])
        self.fails('swap_closed', 'swap_decision', swap='X', request='X-2-reject', tenure=second,
                   decision='reject')
        self.assert_exchanged(before, self.lines())
        self.caller_exit('A')
        self.caller_exit('B')
        report = self.seal()
        self.assertEqual(len(report['swaps']), 1)
        self.restart_desk()
        self.assertEqual(self.seal(), report)

    def test_second_swap_and_same_second_intervals(self):
        first, second = self.stage()
        self.clock(5)
        original, swapped = self.settle_pair()
        self.register('Y', swapped)
        self.vote('Y', second)
        self.vote('Y', first)
        returned = self.lines()
        self.assert_exchanged(swapped, returned)
        self.clock(8)
        self.caller_exit('A')
        self.caller_exit('B')
        report = self.seal()
        self.assertEqual(report['totals'], {'calls': 2, 'intervals': 6, 'seconds': 12})
        self.assertEqual([item['seconds'] for item in report['intervals']], [3, 3, 0, 0, 3, 3])
        self.assertEqual(len(report['swaps']), 2)
        for group in report['swaps']:
            self.assertEqual(group['at'], 5)
            for line in group['lines']:
                self.assertEqual(line['new_start_seq'] - line['old_start_seq'], 2)

    def test_revoked_consent_blocks_new_consult_after_swap(self):
        first, second = self.stage()
        self.clock(5)
        _, swapped = self.settle_pair()
        spare = self.seat('S3', phone='Phone S3')
        self.api('consult', call='A', consult='C9', target=spare)
        self.assertEqual(self.line('A'), swapped['A'])

    def test_error_codes_and_gates(self):
        first, second = self.stage()
        spare = self.seat('S3', phone='Phone S3')
        self.clock(5)
        before = self.lines()
        self.fails('invalid_decision', 'swap_decision', swap='NOPE', request='r1',
                   tenure=first, decision='maybe')
        self.assertEqual(self.fails('unknown_swap', 'swap_decision', swap='NOPE', request='r1',
                                    tenure=first, decision='accept'), 404)
        self.register('X', before)
        self.fails('wrong_participant', 'swap_decision', swap='X', request='r2', tenure=spare,
                   decision='accept')
        self.assertEqual(self.fails('unknown_tenure', 'swap_decision', swap='X', request='r3',
                                    tenure=999, decision='accept'), 404)
        self.fails('id_conflict', 'swap', swap='X', call_a='A', start_a=before['A']['host_since_seq'],
                   call_b='B', start_b=before['B']['host_since_seq'] + 1)
        self.fails('invalid_swap_arguments', 'swap', swap='W', call_a='A',
                   start_a=before['A']['host_since_seq'], call_b='A',
                   start_b=before['B']['host_since_seq'])
        # A pending transfer on one of the calls also holds the swap.
        self.api('swap_decision', swap='X', request='x-a', tenure=first, decision='reject')
        self.start_consult(spare, call='A')
        self.relay.install('handoff', 'before', drop=True)
        self.assertEqual(self.settle()['status'], 'pending')
        self.relay.remove('handoff', 'before')
        self.fails('busy_consultation', 'swap', swap='Y', call_a='A',
                   start_a=self.line('A')['host_since_seq'],
                   call_b='B', start_b=self.line('B')['host_since_seq'])
        self.assertEqual(self.settle()['status'], 'connected')
        self.fails('stale_interval', 'swap', swap='Y', call_a='A',
                   start_a=before['A']['host_since_seq'],
                   call_b='B', start_b=before['B']['host_since_seq'])

    def test_swap_across_shifts_is_refused(self):
        stage_a, stage_b = self.stage()
        self.api('open', shift='other', at=0)
        self.seat('T1', shift='other')
        self.clock(2)
        self.incoming('C', 2, shift='other')
        self.fails('wrong_shift', 'swap', swap='X', call_a='A',
                   start_a=self.line('A')['host_since_seq'], call_b='C',
                   start_b=self.line('C')['host_since_seq'])


if __name__ == '__main__':
    unittest.main()
