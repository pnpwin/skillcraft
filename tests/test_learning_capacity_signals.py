"""Synthetic receipts and a disposable journal for the capacity controller."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning_capacity_signals as capacity
from scripts import learning_timing as clock, learning_timing_store as store


BOOT = '1' * 64
ROUTE = store._tag('provider', 'local')
OTHER = store._tag('provider', 'separate')
MODEL = store._tag('model', 'test-model')


def receipt(start, end, *, kind='foreground', **extra):
    return {'kind': kind, 'operation': 'turn' if kind == 'foreground' else 'reflect', 'client': 'hermes',
            'clock': 'monotonic', 'boot': BOOT, 'start_ms': start, 'end_ms': end,
            'resource': ROUTE, 'model': MODEL, 'outcome': 'completed',
            'input_tokens': 100, 'output_tokens': 20, 'tool_calls': 0, **extra}


def series(*, end=91000, include_probe=True, **extra):
    rows = [receipt(start, start + 1000, **extra) for start in (1000, 3000, 5000)]
    if include_probe:
        rows.extend((receipt(90000, end, **extra), receipt(90500, 93000, kind='background')))
    return rows


class CapacitySignalsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(clock, 'boot_id', return_value=BOOT))
        self.now = self.enterContext(patch.object(clock, 'now_ms', return_value=100000))

    def signals(self, rows):
        signals = capacity.Signals()
        for raw in rows:
            decoded = store._decode(store._encode(raw))
            signals.add({**decoded, 'tool_calls': raw.get('tool_calls')})
        return signals

    def test_overlap_is_the_evidence_needed_for_two(self):
        self.assertEqual(self.signals(series(include_probe=False)).advice({ROUTE}), capacity.Advice())
        healthy = self.signals(series())
        self.assertEqual(healthy.advice({ROUTE}), capacity.Advice(2, 'healthy_overlap'))
        for routes in ({ROUTE, OTHER}, {ROUTE, None}, {None}, set()):
            with self.subTest(routes=routes):
                self.assertEqual(healthy.advice(routes), capacity.Advice())
        for changed in ({'resource': OTHER}, {'start_ms': 91000}, {'outcome': 'cancelled'},
                        {'boot': '2' * 64}, {'clock': 'wall'}, {'end_ms': None}):
            with self.subTest(changed=changed):
                rows = series()
                rows[-1].update(changed)
                self.assertEqual(self.signals(rows).advice({ROUTE}), capacity.Advice())

    def test_slowdown_reduces_capacity_and_decays_with_waiter_age(self):
        self.now.return_value = 94000
        slow = self.signals(series(end=94000))
        for waited, delay in ((0, 3000), (1500, 1500), (40000, 0)):
            self.assertEqual(slow.advice({ROUTE}, waited_ms=waited),
                             capacity.Advice(1, 'foreground_slowdown', delay))
        self.assertEqual(slow.advice({OTHER}), capacity.Advice())
        self.now.return_value = 95000
        self.assertEqual(slow.advice({ROUTE}).delay_ms, 2000)
        self.now.return_value = 97000
        self.assertEqual(self.signals(series(end=94000)).advice({ROUTE}).delay_ms, 0)
        self.now.return_value = 190000
        very_slow = self.signals(series(end=190000))
        self.assertEqual(very_slow.advice({ROUTE}), capacity.Advice(1, 'foreground_slowdown', 60000))
        self.now.return_value = 200000
        self.assertEqual(very_slow.advice({ROUTE}).delay_ms, 50000)

    def test_one_good_result_after_a_slow_overlap_cannot_reopen_the_second_slot(self):
        samples = series(end=94000)
        for i in range(3):
            start = 100000 + 2000 * i
            samples.extend([receipt(start, start + 1000), receipt(start + 500, start + 900, kind='background')])
            self.now.return_value = start + 1000
            expected = capacity.Advice(1, 'recovering') if i < 2 else capacity.Advice(2, 'healthy_overlap')
            self.assertEqual(self.signals(samples + samples).advice({ROUTE}), expected)

    def test_overlapping_recovery_turns_count_only_once(self):
        samples = series(end=94000)
        samples.extend([receipt(99000, 100000, kind='background'),
                        *[receipt(start, start + 600) for start in (99000, 99100, 99200)]])
        self.assertEqual(self.signals(samples).advice({ROUTE}), capacity.Advice(1, 'recovering'))

    def test_slowdown_survives_overlap_but_adjacent_turns_count_towards_recovery(self):
        for start in (93999, 94000, 94001):
            with self.subTest(start=start):
                samples = series(end=94000) + [receipt(93000, 94500, kind='background'), receipt(start, start + 1000)]
                self.now.return_value = 95010
                signals = self.signals(samples)
                self.assertEqual(signals.advice({ROUTE}), capacity.Advice(1, 'foreground_slowdown', 1990))
                self.assertEqual(signals.advice({ROUTE}, waited_ms=2500).delay_ms, 500)
                samples.extend([receipt(96000, 99000, kind='background'), receipt(96000, 97000), receipt(97000, 98000)])
                self.now.return_value = 99000
                self.assertEqual(self.signals(samples).advice({ROUTE}).limit, 1 if start < 94000 else 2)
                self.assertEqual(self.signals(samples + [receipt(98000, 99000)]).advice({ROUTE}).limit, 2)

    def test_uncertain_slow_end_must_precede_the_first_recovery_turn(self):
        for start in (94009, 94010):
            with self.subTest(start=start):
                samples = series(end=94000, client='opencode')
                samples.append(receipt(93000, 99000, kind='background'))
                samples.extend(receipt(s, s + 1000, client='opencode') for s in (start, 96000, 98000))
                for row in samples:
                    if row['kind'] == 'foreground':
                        a, b = row['start_ms'], row['end_ms']
                        row.update(clock='wall', capture_boot=BOOT, capture_start_ms=a + 10, capture_end_ms=b + 10,
                                   delivery={'start_ms': a, 'end_ms': b, 'uncertainty_ms': 10})
                self.assertEqual(self.signals(samples).advice({ROUTE}).limit, 1 if start < 94010 else 2)

    def test_idle_and_different_work_cannot_clear_a_provider_slowdown(self):
        slow = series(end=94000)
        self.now.return_value = 96000
        idle = self.signals(slow + [receipt(95000, 96000)])
        self.assertEqual(idle.advice({ROUTE}), capacity.Advice(1, 'foreground_slowdown', 1000))
        wide = [receipt(s, s + 1000, input_tokens=1024) for s in (7000, 9000, 11000, 94000, 95000, 96000)]
        wide.append(receipt(94000, 97000, kind='background'))
        self.now.return_value = 97000
        self.assertEqual(self.signals(wide).advice({ROUTE}).limit, 2)
        self.assertEqual(self.signals(slow + wide).advice({ROUTE}).limit, 1)

    def test_incomplete_receipt_may_have_finished_after_recovery(self):
        samples = series(end=94000) + [receipt(94000, 99000, kind='background')]
        samples.extend(receipt(s, s + 1000) for s in (94000, 96000, 98000))
        for end in (98989, 98990, 98999, 99000, 99001):
            with self.subTest(end=end):
                uncertain = receipt(98000, end, clock='wall', client='opencode', capture_boot=BOOT,
                                    capture_start_ms=98010, capture_end_ms=end + 10, output_tokens=None,
                                    delivery={'start_ms': 98000, 'end_ms': end, 'uncertainty_ms': 10})
                for resource in (ROUTE, None, OTHER):
                    with self.subTest(resource=resource):
                        signals = self.signals(samples + [{**uncertain, 'resource': resource}])
                        expected = 2 if resource == OTHER or end + 10 < 99000 else 1
                        self.assertEqual(signals.advice({ROUTE}).limit, expected)

    def test_newer_results_do_not_shorten_a_longer_outstanding_delay(self):
        samples = series(end=100000) + [receipt(100000, 105000, kind='background'), receipt(100000, 102000)]
        samples.extend(receipt(start, start + 1000) for start in (102000, 103000, 104000))
        self.now.return_value = 105000
        signals = self.signals(samples)
        self.assertEqual(signals.advice({ROUTE}), capacity.Advice(1, 'foreground_slowdown', 4000))
        self.now.return_value = 109000
        self.assertEqual(signals.advice({ROUTE}), capacity.Advice(2, 'healthy_overlap'))

    def test_slow_first_text_is_visible_even_when_total_time_stays_the_same(self):
        self.now.return_value = 91000
        rows = series()
        rows[-1]['end_ms'] = 90950
        for row in rows[:3]:
            row['first_text_ms'] = row['start_ms'] + 100
        rows[3]['first_text_ms'] = 90800
        self.assertEqual(self.signals(rows).advice({ROUTE}), capacity.Advice(1, 'foreground_slowdown', 700))
        rows[3]['first_text_ms'] = 90400  # the background started after the first text
        self.assertEqual(self.signals(rows).advice({ROUTE}), capacity.Advice(2, 'healthy_overlap'))
        rows[3]['first_text_ms'] = 90800
        del rows[0]['first_text_ms']
        self.assertEqual(self.signals(rows).advice({ROUTE}), capacity.Advice())

    def test_first_text_recovery_requires_first_text_under_load(self):
        samples = series()
        for row in samples[:3]:
            row['first_text_ms'] = row['start_ms'] + 100
        samples[3]['first_text_ms'] = 90800
        for start in (91000, 92000, 93000):
            samples.append(receipt(start, start + 1000))
        samples.append(receipt(93000, 94000, kind='background'))
        self.assertEqual(self.signals(samples).advice({ROUTE}).limit, 1)
        samples.extend([receipt(94000, 95000, first_text_ms=94100), receipt(94500, 98000, kind='background')])
        for start in (95000, 96000, 97000):
            samples.append(receipt(start, start + 1000, first_text_ms=start + 100))
            self.assertEqual(self.signals(samples).advice({ROUTE}).limit, 2 if start == 97000 else 1)

    def test_missing_first_text_controls_still_require_independent_evidence(self):
        samples = series()
        samples[3]['first_text_ms'] = 90800
        samples.append(receipt(91000, 94000, kind='background'))
        for start in (91000, 92000, 93000):
            samples.append(receipt(start, start + 1000))
            expected = capacity.Advice(2, 'healthy_overlap') if start == 93000 else capacity.Advice()
            self.assertEqual(self.signals(samples).advice({ROUTE}), expected)

    def test_aligned_delivery_and_native_timings_are_separate(self):
        rows = series(client='opencode')
        for row in rows[:-1]:
            start, end = row['start_ms'], row['end_ms']
            row.update(clock='wall', capture_boot=BOOT, capture_start_ms=start + 10, capture_end_ms=end + 10,
                       delivery={'start_ms': start, 'end_ms': end, 'uncertainty_ms': 10})
        self.assertEqual(self.signals(rows).advice({ROUTE}), capacity.Advice(2, 'healthy_overlap'))
        rows[0]['clock'] = 'monotonic'
        self.assertEqual(self.signals(rows).advice({ROUTE}), capacity.Advice())
        rows[0]['clock'] = 'wall'
        rows[-1]['end_ms'] = 90005  # at one valid translation these intervals are disjoint
        rows[-1]['start_ms'] = 89995
        self.assertEqual(self.signals(rows).advice({ROUTE}), capacity.Advice())

    def test_baseline_requires_unique_clean_and_comparable_work(self):
        for changed in ({'client': 'codex_cli'}, {'model': '3' * 64}, {'input_tokens': 1000},
                        {'output_tokens': None}, {'tool_calls': 1}, {'tool_calls': None}):
            with self.subTest(changed=changed):
                rows = series()
                rows[3].update(changed)
                self.assertEqual(self.signals(rows).advice({ROUTE}), capacity.Advice())
        rows = series()
        rows.append(receipt(1100, 1700, kind='background', resource=None, outcome='unknown'))
        self.assertEqual(self.signals(rows).advice({ROUTE}), capacity.Advice())
        self.assertEqual(self.signals([rows[0]] * 3 + rows[3:5]).advice({ROUTE}), capacity.Advice())
        self.assertEqual(self.signals(rows[:5] + [receipt(95000, None)]).advice({ROUTE}), capacity.Advice())

    def test_isolation_treats_touching_endpoints_as_disjoint_and_detects_nested_calls(self):
        rows = [receipt(0, 1000, kind='background'), receipt(2000, 3000, kind='background')]
        self.assertEqual(self.signals([*series(), *rows]).advice({ROUTE}).limit, 2)
        rows = [receipt(500, 6999, kind='background'), receipt(650, 699, kind='background')]
        self.assertEqual(self.signals([*series(), *rows]).advice({ROUTE}).limit, 1)

    def test_stored_cooldown_covers_an_unknown_provider_on_either_side(self):
        for basis, throttle in (('provider_throttled', True), ('provider_failure', False)):
            for failed, routes in ((ROUTE, {None}), (None, {ROUTE}), (None, {None}), (ROUTE, {OTHER, None})):
                with self.subTest(basis=basis, failed=failed, routes=routes):
                    self.now.return_value = 100000
                    bad = receipt(98000, 99000, kind='background', outcome='error',
                                  throttled=throttle, resource=failed)
                    signals = capacity.Signals()
                    signals.observe(self.open_journal([bad]))
                    self.assertEqual(signals.advice(routes, waited_ms=100000), capacity.Advice(1, basis, 59000))
                    self.now.return_value = 159000
                    self.assertEqual(signals.advice(routes), capacity.Advice())

    def test_expired_unknown_failure_cannot_restore_an_older_two_slot_limit(self):
        bad = receipt(98000, 99000, kind='background', outcome='error', resource=None)
        signals = self.signals([*series(), bad])
        self.now.return_value = 159000
        self.assertEqual(signals.advice({ROUTE}), capacity.Advice())
        self.now.return_value = 165000
        for row in (receipt(160000, 161000), receipt(160500, 162000, kind='background')):
            signals.add(row)
        self.assertEqual(signals.advice({ROUTE}), capacity.Advice(2, 'healthy_overlap'))

    def test_bad_provider_result_has_fixed_expiry_and_never_uses_waiter_age(self):
        for outcome, throttle, start, basis in (
                ('error', True, None, 'provider_throttled'),
                ('error', False, 98000, 'provider_failure'),
                ('timeout', False, 98000, 'provider_failure')):
            with self.subTest(basis=basis, outcome=outcome):
                self.now.return_value = 100000
                bad = receipt(start, 99000, kind='background', outcome=outcome, throttled=throttle)
                signals = self.signals([*series(), bad])
                self.assertEqual(signals.advice({ROUTE}, waited_ms=100000), capacity.Advice(1, basis, 59000))
                self.assertEqual(signals.advice({OTHER}), capacity.Advice())
                self.now.return_value = 110000
                signals.add(store._decode(store._encode(bad)))
                self.assertEqual(signals.advice({ROUTE, None}), capacity.Advice(1, basis, 49000))
                self.now.return_value = 159000
                self.assertEqual(signals.advice({ROUTE}), capacity.Advice())

    def test_unmeasured_boot_and_stale_observations(self):
        no_dispatch = receipt(None, 99000, kind='background', outcome='timeout', no_dispatch=True)
        self.assertEqual(self.signals([no_dispatch]).advice({ROUTE}), capacity.Advice())
        self.now.return_value = 2000000
        self.assertEqual(self.signals(series()).advice({ROUTE}), capacity.Advice())
        with patch.object(clock, 'boot_id', return_value=None):
            self.assertEqual(self.signals(series()).advice({ROUTE}), capacity.Advice())

    def test_incomplete_current_evidence_blocks_only_a_potentially_affected_route(self):
        for uncertain in (receipt(98000, None, kind='background'),
                          receipt(None, 99000, kind='background'),
                          receipt(99000, 101000, kind='foreground')):
            with self.subTest(uncertain=uncertain):
                self.assertEqual(self.signals([*series(), uncertain]).advice({ROUTE}), capacity.Advice())
                self.assertEqual(self.signals([*series(), {**uncertain, 'resource': OTHER}]).advice({ROUTE}),
                                 capacity.Advice(2, 'healthy_overlap'))

    def open_journal(self, rows):
        folder = self.enterContext(TemporaryDirectory())
        path = Path(folder) / 'journal.sqlite'
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute('CREATE TABLE messages (seq INTEGER PRIMARY KEY, content TEXT)')
            writer.execute('CREATE TABLE outcome_attempts (id TEXT PRIMARY KEY, tool_calls INTEGER, session TEXT)')
            store._install(writer, 0)
            for number, row in enumerate(rows):
                key = str(number)
                writer.execute('INSERT INTO outcome_attempts VALUES(?,?,?)', (key, row.get('tool_calls'), 'private'))
                writer.execute("INSERT INTO request_timings VALUES(?,?,'turn',NULL,?)",
                               (key, key, store._encode(row)))
        return self.enterContext(closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)))

    def test_observe_uses_only_timing_and_numeric_workload_without_recording(self):
        rows = series()
        journal = self.open_journal(rows)
        journal.set_authorizer(lambda action, table, column, *_:
                               sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ
                               and (table, column) in {('messages', 'content'), ('outcome_attempts', 'session')}
                               else sqlite3.SQLITE_OK)
        self.assertFalse(store.active(journal))
        signals = capacity.Signals()
        signals.observe(journal)
        signals.observe(journal)
        self.assertEqual(signals.advice({ROUTE}), capacity.Advice(2, 'healthy_overlap'))

        for count in (None, 1):
            rows[3]['tool_calls'] = count
            signals = capacity.Signals()
            signals.observe(self.open_journal(rows))
            self.assertEqual(signals.advice({ROUTE}), capacity.Advice())

    def test_observe_combines_timing_from_multiple_journals(self):
        rows = series()
        for first, second in ((rows[:3], rows[3:]), (rows[3:], rows[:3])):
            signals = capacity.Signals()
            signals.observe(self.open_journal(first))
            self.assertEqual(signals.advice({ROUTE}), capacity.Advice())
            signals.observe(self.open_journal(second))
            self.assertEqual(signals.advice({ROUTE}), capacity.Advice(2, 'healthy_overlap'))

    def test_more_journals_preserve_previous_pressure_and_incomplete_evidence(self):
        for reading, expected in (
                (receipt(None, 99000, kind='background', throttled=True, outcome='error'),
                 capacity.Advice(1, 'provider_throttled', 59000)),
                (receipt(98000, None, kind='background'), capacity.Advice())):
            with self.subTest(reading=reading):
                signals = capacity.Signals()
                signals.observe(self.open_journal([reading]))
                signals.observe(self.open_journal(series()))
                self.assertEqual(signals.advice({ROUTE}), expected)

    def test_observe_bounds_and_deduplicates_receipts(self):
        rows = series()
        signals = capacity.Signals()
        signals.observe(self.open_journal(rows[:2]))
        signals.observe(self.open_journal([rows[0]] * 36 + rows[3:]))
        self.assertEqual(signals.advice({ROUTE}), capacity.Advice())
        old = receipt(1000, 2000, boot='2' * 64)
        signals = capacity.Signals()
        signals.observe(self.open_journal(rows + [old] * capacity._SAMPLE_LIMIT))
        self.assertEqual(signals.advice({ROUTE}), capacity.Advice())

    def test_corrupt_unsupported_and_lost_receipts_fail_closed(self):
        signals = capacity.Signals()
        signals.observe(self.open_journal(series()[:-1]))
        self.assertEqual(signals.advice({ROUTE}), capacity.Advice())
        for bad in (self.open_journal([{'kind': 'corrupt'}]),
                    self.enterContext(closing(sqlite3.connect(':memory:')))):
            signals = capacity.Signals()
            signals.observe(bad)
            signals.observe(self.open_journal(series()))
            self.assertEqual(signals.advice({ROUTE}), capacity.Advice())
