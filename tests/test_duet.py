import unittest

from tests.harness import TheatreCase, example, scenario
from transport import api_path, request_json


class DuetTests(TheatreCase):
    def duet_case(self, name):
        return next(case for case in example('duet')['cases'] if case['name'] == name)

    def build_duet(self, a, b, registration=None):
        book = self.finalize(example('codebook'))
        for show, spec in (('A', a), ('B', b)):
            rows = [{'cue_id': spec['cue_id'], 'window': spec['window']}]
            preview = self.preview(book['codebook_id'], rows)
            release = self.freeze(preview['preview_id'])
            self.open_show(release, show=show)
        pack = example('duet')
        return self.register_duet(pack['registration'] if registration is None else registration)

    def duet_order(self, show, cue, status=200):
        return self.post(('shows', show, 'cues'),
                         {'order_id': 'cue-1', 'cue_id': cue}, status)

    def play_ticks(self, case, first_beat=1, last_beat=None):
        observed = []
        last = len(case['ticks']) if last_beat is None else last_beat
        for beat in range(first_beat, last + 1):
            expected = case['ticks'][beat - 1]
            result = self.duet_tick(beat)
            owners = [owner['show_id'] for owner in result['owners']]
            observed.append([beat, result['vibration'], owners])
            self.assertEqual([beat, result['vibration'], owners], expected)
        return observed

    def test_shared_one_vibration_and_books(self):
        case = self.duet_case('shared')
        registered = self.build_duet(case['a'], case['b'])
        self.assertEqual((registered['duet_id'], registered['show_ids'], registered['status']),
                         ('rehearsal', ['A', 'B'], 'registered'))
        self.duet_order('A', case['a']['cue_id'])
        self.play_ticks(case, 1, 1)
        self.duet_order('B', case['b']['cue_id'])
        self.play_ticks(case, 2)
        a_receipt = self.post(('shows', 'A', 'reconcile'), {'order_id': 'cue-1'})['receipt']
        self.assertEqual(a_receipt['duet_id'], 'rehearsal')
        self.assertEqual(a_receipt['formed_at'], 2)
        sealed_a = self.post(('shows', 'A', 'close'), {}, 200)
        waiting = self.post(('shows', 'B', 'close'), {}, 202)
        self.assertEqual(waiting['missing'], ['散场'])
        b_receipt = self.post(('shows', 'B', 'reconcile'), {'order_id': 'cue-1'})['receipt']
        sealed_b = self.post(('shows', 'B', 'close'), {}, 200)
        book_a = self.read_book(sealed_a['book_id'])
        book_b = self.read_book(sealed_b['book_id'])
        self.assertEqual(book_a['entries'][0]['receipt'], a_receipt)
        self.assertEqual(book_b['entries'][0]['receipt'], b_receipt)
        shared_a = next(beat for beat in a_receipt['beats'] if beat['beat'] == 2)
        shared_b = next(beat for beat in b_receipt['beats'] if beat['beat'] == 2)
        self.assertEqual(shared_a, shared_b)
        self.assertEqual(shared_a['vibration'], 'L')
        self.assertEqual(book_a['release_id'], 1)
        self.assertEqual(book_b['release_id'], 2)
        scenario('duet-shared', {'a': case['a'], 'b': case['b']},
                 case['ticks'], case['ticks'],
                 {'shared': shared_a, 'books': [book_a['book_id'], book_b['book_id']]},
                 {'shared': shared_b, 'books': [book_a['book_id'], book_b['book_id']]},
                 ['device/duets.py', 'console/duets.py', 'archive/sealing.py'],
                 'Both receipts cite the same vibration identity on beat 2.')

    def test_shift_keeps_started_owner(self):
        case = self.duet_case('shift')
        self.build_duet(case['a'], case['b'])
        self.duet_order('A', case['a']['cue_id'])
        self.play_ticks(case, 1, 1)
        accepted = self.duet_order('B', case['b']['cue_id'])
        self.assertEqual(accepted['start_beat'], 3)
        self.play_ticks(case, 2)
        receipt = self.post(('shows', 'B', 'reconcile'), {'order_id': 'cue-1'})['receipt']
        self.assertEqual([beat['beat'] for beat in receipt['beats']], [3, 4])
        self.assertEqual([beat['vibration'] for beat in receipt['beats']], ['S', 'S'])
        a = self.post(('shows', 'A', 'reconcile'), {'order_id': 'cue-1'})['receipt']
        self.assertEqual(a['beats'], [{'beat': 1, 'vibration': 'S', 'vibration_id': 'v1'},
                                      {'beat': 2, 'vibration': 'L', 'vibration_id': 'v2'}])

    def test_conflict_rejects_new_order_and_keeps_promise(self):
        case = self.duet_case('conflict')
        self.build_duet(case['a'], case['b'])
        self.duet_order('A', case['a']['cue_id'])
        self.play_ticks(case, 1, 1)
        rejected = self.duet_order('B', case['b']['cue_id'], 409)
        self.assertIn('no shared arrangement', rejected['message'])
        observed = self.play_ticks(case, 2)
        self.assertEqual(observed, [[2, 'L', ['A']], [3, None, []]])
        receipt = self.post(('shows', 'A', 'reconcile'), {'order_id': 'cue-1'})['receipt']
        self.assertEqual([part['vibration'] for part in receipt['beats']], ['S', 'L'])

    def test_unstarted_order_may_shift(self):
        case = self.duet_case('move_unstarted')
        self.build_duet(case['a'], case['b'])
        self.duet_order('A', case['a']['cue_id'])
        accepted_b = self.duet_order('B', case['b']['cue_id'])
        self.assertEqual(accepted_b['start_beat'], 2)
        self.play_ticks(case, 1)

    def test_no_backfill_after_late_order(self):
        case = self.duet_case('no_backfill')
        self.build_duet(case['a'], case['b'])
        self.duet_order('A', case['a']['cue_id'])
        self.play_ticks(case, 1, 2)
        accepted_b = self.duet_order('B', case['b']['cue_id'])
        self.assertEqual(accepted_b['start_beat'], 3)
        self.play_ticks(case, 3)
        replayed_one = self.duet_tick(1)
        self.assertEqual([owner['show_id'] for owner in replayed_one['owners']], ['A'])
        replayed_two = self.duet_tick(2)
        self.assertEqual([owner['show_id'] for owner in replayed_two['owners']], ['A'])
        receipt = self.post(('shows', 'B', 'reconcile'), {'order_id': 'cue-1'})['receipt']
        self.assertEqual([part['beat'] for part in receipt['beats']], [3, 4])

    def test_choices_after_first_tick(self):
        choice = example('duet')['choices_after_first_tick']
        for index, option in enumerate(choice['b_options']):
            with self.subTest(option=option):
                self.tearDown()
                self.setUp()
                self.build_duet(choice['a'], option)
                self.duet_order('A', choice['a']['cue_id'])
                self.duet_tick(1)
                status = choice['b_status_if_a_started'][index]
                self.duet_order('B', option['cue_id'], status)

    def test_registration_rules(self):
        book = self.finalize(example('codebook'))
        release = self.release()
        self.open_show(release, show='A')
        self.open_show(release, show='B')
        pack = example('duet')
        self.post(('duets',), pack['registration'] | {'show_ids': ['A', 'A']}, 409)
        self.post(('duets',), pack['registration'] | {'show_ids': ['A', 'ghost']}, 404)
        registered = self.register_duet(pack['registration'])
        self.assertEqual(self.register_duet(pack['registration']), registered)
        self.post(('duets',), pack['registration'] | {'duet_id': 'other'}, 409)
        self.post(('duets',), pack['registration'] | {'show_ids': ['A', 'C']}, 409)
        self.post(('duets',), pack['registration'] | {'device_id': 'pad-2'}, 409)
        self.duet_order('A', '入场')
        self.assertEqual(self.register_duet(pack['registration']), registered)
        self.tick(1, show='A', status=409)
        self.tick(1, show='B', status=409)
        self.duet_tick(2, status=409)

    def test_unknown_duet_tick(self):
        self.post(('duets', 'nowhere', 'ticks'), {'beat': 1}, 404)

    def test_pending_registration_blocks_dispatch(self):
        case = self.duet_case('shared')
        book = self.finalize(example('codebook'))
        for show, spec in (('A', case['a']), ('B', case['b'])):
            preview = self.preview(book['codebook_id'],
                                   [{'cue_id': spec['cue_id'], 'window': spec['window']}])
            self.open_show(self.freeze(preview['preview_id']), show=show)
        self.discard_reply('POST', 'device', 'duets')
        pending = self.register_duet(example('duet')['registration'], 202)
        self.assertEqual(pending['status'], 'pending_registration')
        self.duet_order('A', case['a']['cue_id'], 409)
        resumed = self.register_duet(example('duet')['registration'])
        self.assertEqual(resumed['status'], 'registered')
        self.assertEqual(self.duet_order('A', case['a']['cue_id'])['status'], 'accepted')

    def test_registration_resumes_after_beats(self):
        case = self.duet_case('shift')
        self.build_duet(case['a'], case['b'])
        registered = self.register_duet(example('duet')['registration'])
        self.duet_order('A', case['a']['cue_id'])
        self.play_ticks(case, 1, 1)
        self.assertEqual(self.register_duet(example('duet')['registration']), registered)

    def test_lost_replies_and_reopen(self):
        case = self.duet_case('shared')
        self.build_duet(case['a'], case['b'])
        self.discard_reply('POST', 'device', 'shows', 'A', 'orders')
        pending = self.duet_order('A', case['a']['cue_id'], 202)
        self.assertEqual(pending['status'], 'pending_dispatch')
        first = self.duet_tick(1)
        resumed = self.duet_order('A', case['a']['cue_id'])
        self.assertEqual(resumed['status'], 'accepted')
        self.duet_order('B', case['b']['cue_id'])
        self.discard_reply('POST', 'device', 'duets', 'rehearsal', 'ticks')
        from transport import TransportError
        with self.assertRaises(TransportError):
            self.duet_tick(2, via_relay=True)
        self.restart_device()
        self.restart_console()
        self.assertEqual(self.duet_tick(1), first)
        replayed = self.duet_tick(2)
        self.assertEqual([owner['show_id'] for owner in replayed['owners']], ['A', 'B'])
        self.play_ticks(case, 3)
        receipt_a = self.post(('shows', 'A', 'reconcile'), {'order_id': 'cue-1'})['receipt']
        receipt_b = self.post(('shows', 'B', 'reconcile'), {'order_id': 'cue-1'})['receipt']
        self.assertEqual(replayed['vibration_id'], receipt_a['beats'][1]['vibration_id'])
        self.assertEqual(replayed['vibration_id'], receipt_b['beats'][0]['vibration_id'])
        self.assertEqual(self.duet_ticks_in_db()[0],
                         [(1, 'S', 'v1'), (2, 'L', 'v2'), (3, 'S', 'v3')])

    def test_conflicting_receipt_is_refused(self):
        case = self.duet_case('shift')
        self.build_duet(case['a'], case['b'])
        self.duet_order('A', case['a']['cue_id'])
        self.play_ticks(case, 1, 1)
        self.duet_order('B', case['b']['cue_id'])
        self.play_ticks(case, 2)
        self.post(('shows', 'B', 'reconcile'), {'order_id': 'cue-1'})
        self.relay_receipt_from('A', 'cue-1', 'B')
        self.post(('shows', 'A', 'reconcile'), {'order_id': 'cue-1'}, 409)
        sealed = self.post(('shows', 'A', 'close'), {}, 202)
        self.assertEqual(sealed['missing'], ['入场'])


class DuetDemoTests(TheatreCase):
    def _install_pair(self, a, b, pack):
        book = self.finalize(example('codebook'))
        releases = {}
        for show, spec in (('A', a), ('B', b)):
            preview = self.preview(book['codebook_id'],
                                   [{'cue_id': spec['cue_id'], 'window': spec['window']}])
            release = self.freeze(preview['preview_id'])
            releases[show] = release
            self.open_show(release, show=show)
        self.register_duet(pack['registration'])
        return releases

    def test_duet_day(self):
        pack = example('duet')
        shared = next(item for item in pack['cases'] if item['name'] == 'shared')
        releases = self._install_pair(shared['a'], shared['b'], pack)
        first = self.post(('shows', 'A', 'cues'),
                          {'order_id': 'cue-1', 'cue_id': shared['a']['cue_id']})
        self.assertEqual(first['start_beat'], 1)
        beat_one = self.duet_tick(1)
        early = self.post(('shows', 'B', 'cues'),
                          {'order_id': 'cue-1', 'cue_id': shared['b']['cue_id']})
        self.assertEqual(early['start_beat'], 2)
        beat_two = self.duet_tick(2)
        beat_three = self.duet_tick(3)
        a = self.post(('shows', 'A', 'reconcile'), {'order_id': 'cue-1'})['receipt']
        b = self.post(('shows', 'B', 'reconcile'), {'order_id': 'cue-1'})['receipt']
        book_a = self.read_book(self.post(('shows', 'A', 'close'), {}, 200)['book_id'])
        book_b = self.read_book(self.post(('shows', 'B', 'close'), {}, 200)['book_id'])
        shared_a = next(part for part in a['beats'] if part['beat'] == 2)
        shared_b = next(part for part in b['beats'] if part['beat'] == 2)
        book_shared_a = next(part for part in book_a['entries'][0]['receipt']['beats']
                             if part['beat'] == 2)
        book_shared_b = next(part for part in book_b['entries'][0]['receipt']['beats']
                             if part['beat'] == 2)
        ticks = [[beat_one['beat'], beat_one['vibration'],
                  [owner['show_id'] for owner in beat_one['owners']]],
                 [beat_two['beat'], beat_two['vibration'],
                  [owner['show_id'] for owner in beat_two['owners']]],
                 [beat_three['beat'], beat_three['vibration'],
                  [owner['show_id'] for owner in beat_three['owners']]]]
        expected_ticks = [[1, 'S', ['A']], [2, 'L', ['A', 'B']], [3, 'S', ['B']]]
        expected_shared = {'beat': 2, 'vibration': 'L', 'vibration_id': 'v2'}
        self.assertEqual(ticks, expected_ticks)
        self.assertEqual(shared_a, expected_shared)
        self.assertEqual(shared_b, shared_a)
        self.assertEqual(book_shared_a, shared_a)
        self.assertEqual(book_shared_b, shared_a)
        self.assertEqual([book_a['book_id'], book_b['book_id']], [1, 2])
        self.assertEqual([book_a['release_id'], book_b['release_id']],
                         [releases['A']['release_id'], releases['B']['release_id']])
        observed = {'ticks': ticks, 'shared': shared_a,
                    'books': [book_a['book_id'], book_b['book_id']],
                    'book_shared': [book_shared_a, book_shared_b]}
        scenario('duet-demo', {'registration': pack['registration'], 'show_a': shared['a'],
                               'show_b': shared['b']},
                 {'ticks': expected_ticks, 'shared': expected_shared,
                  'books': [1, 2], 'book_shared': [expected_shared, expected_shared]},
                 observed, {'shared': shared_b}, {'shared': book_shared_b},
                 ['device/duets.py', 'console/duets.py', 'archive/sealing.py'],
                 'The shared beat 2 vibrates once; both books cite vibration v2.')

    def test_duet_shift_demo(self):
        pack = example('duet')
        shift = next(item for item in pack['cases'] if item['name'] == 'shift')
        releases = self._install_pair(shift['a'], shift['b'], pack)
        self.post(('shows', 'A', 'cues'), {'order_id': 'cue-1', 'cue_id': shift['a']['cue_id']})
        self.duet_tick(1)
        moved = self.post(('shows', 'B', 'cues'),
                          {'order_id': 'cue-1', 'cue_id': shift['b']['cue_id']})
        self.assertEqual(moved['start_beat'], 3)
        observed = [[tick['beat'], tick['vibration'],
                     [owner['show_id'] for owner in tick['owners']]]
                    for tick in (self.duet_tick(2), self.duet_tick(3), self.duet_tick(4))]
        self.assertEqual(observed, shift['ticks'][1:])
        b = self.post(('shows', 'B', 'reconcile'), {'order_id': 'cue-1'})['receipt']
        self.assertEqual([part['beat'] for part in b['beats']], [3, 4])
        self.assertEqual([part['vibration'] for part in b['beats']], ['S', 'S'])
        self.assertEqual(releases['B']['cues'][0]['start_beat'], 2)


if __name__ == '__main__':
    unittest.main()
