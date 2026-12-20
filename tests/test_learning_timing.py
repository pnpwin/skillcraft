"""A local receipt window, native stream events and provider execution are different."""
import unittest

from scripts import learning_timing as timing


def trace(begin, end, *chunks, boot='same'):
    return {'clock': 'monotonic', 'boot': boot, 'start_ms': begin, 'end_ms': end,
            'outcome': 'completed', 'fragments_ms': list(chunks)}


class TimingTests(unittest.TestCase):
    def test_only_confirmed_observations_and_aligned_intervals(self):
        record = dict(trace(130, 580, 150, 300, 550), queued_ms=100, output_tokens=20)
        result = timing.measure(record)
        self.assertEqual(result['first_text_latency_ms'], 20)
        self.assertEqual(result['duration_ms'], 450)
        self.assertEqual(result['queue_wait_ms'], 30)
        self.assertEqual(result['output_tokens_per_second'], 50)
        self.assertEqual(timing.measure(dict(record, queued_ms=130))['queue_wait_ms'], 0)
        self.assertIsNone(timing.measure(dict(record, queued_ms=131))['queue_wait_ms'])
        self.assertIsNone(timing.measure(dict(record, outcome='error'))['output_tokens_per_second'])
        self.assertIsNone(timing.measure(dict(record, outcome='cancelled'))['output_tokens_per_second'])
        self.assertIsNone(timing.measure(dict(record, output_tokens=True))['output_tokens_per_second'])

    def test_missing_and_contradictory_stream_samples_never_infer_first_text(self):
        for marks in ([], [0], [1, 200], [30, 20], [99, 'body'], [21, None], [True, 5]):
            with self.subTest(marks=marks):
                result = timing.measure(dict(trace(10, 100, *marks), output_tokens=2))
                self.assertIsNone(result['first_text_latency_ms'])
                self.assertIsNone(result['output_tokens_per_second'])
        self.assertIsNone(timing.measure(dict(trace(1, 100, 4), output_tokens=10))['output_tokens_per_second'])
        self.assertIsNone(timing.measure(dict(trace(1, 100, 5), first_text_ms=7))['first_text_latency_ms'])
        self.assertIsNone(timing.measure(dict(trace(40, 30, 50)))['duration_ms'])
        conflict = dict(trace(300, 200, 220, 260), output_tokens=2)
        self.assertIsNone(timing.measure(conflict)['output_tokens_per_second'])

    def test_overlap_is_not_proof_of_interleaving(self):
        a = trace(10, 120, 25, 45, 80)
        for b, overlap, interleaved in (
            (trace(120, 150, 140), 0, False),
            (trace(110, 150, 130, 135), 10, False),
            (trace(20, 100, 30, 55), 80, True),
            (trace(20, 100, 50), 80, True),
            (trace(20, 100, 45, 45), 80, True),
            (trace(10, 100, 25, 80), 90, True),
            (trace(110, 120), 10, None),
        ):
            expected = {'overlap_ms': overlap, 'interleaved': interleaved}
            self.assertEqual(timing.compare(a, b), expected)
            self.assertEqual(timing.compare(b, a), expected)
        self.assertIsNone(timing.compare(trace(0, 5, 1, 2), trace(0, 5, 2))['interleaved'])

    def test_missing_boot_reboot_or_mixed_clock_domains_are_unknown(self):
        a = trace(10, 100, 20, 90)
        b = trace(10, 100, 30, 70)
        for extra in ({'boot': 'later'}, {'boot': None}, {'clock': 'wall'},
                      {'clock': 'relative'}, {'start_ms': 110}, {'end_ms': None}):
            self.assertEqual(timing.compare(a, {**b, **extra}), {'overlap_ms': None, 'interleaved': None})
        for unknown in (None, '', ' '):
            self.assertIsNone(timing.compare(trace(0, 1, boot=unknown), trace(0, 1, boot=unknown))['overlap_ms'])

    def test_delivery_never_claims_an_order_at_the_clock_uncertainty_limit(self):
        fg = dict(trace(100, 300, 120, 280), uncertainty_ms=40)
        cases = [
            (trace(10, 100, 70), (False, None, None)),
            (trace(10, 101, 80), (None, None, None)),
            (trace(10, 140, 123), (None, None, None)),
            (trace(10, 141, 119), (True, None, False)),
            (trace(100, 340, 140), (True, None, None)),
            (trace(150, 200, 160), (True, 50, None)),
            (trace(150, 200, 161), (True, 50, True)),
            (trace(150, 200), (True, 50, None)),
            (trace(300, 400, 355), (None, None, None)),
            (trace(340, 400, 355), (False, None, None)),
        ]
        for bg, expected in cases:
            with self.subTest(bg=bg):
                self.assertEqual(timing._delivery_pair(fg, bg), expected)

    def test_delivery_ambiguity_is_not_counted_as_a_negative_result_in_either_sort_order(self):
        fg = {'kind': 'foreground', 'capture_boot': 'same', 'outcome': 'completed',
              'delivery': {'start_ms': 100, 'end_ms': 300, 'uncertainty_ms': 40}}
        backgrounds = [dict(trace(start, end), kind='background')
                       for start, end in ((20, 130), (310, 340), (160, 240), (340, 400), (190, 190))]
        status = timing.report([fg, *backgrounds])['delivery_overlap']
        self.assertEqual(status['comparable_pairs'], 3)
        self.assertEqual(status['unknown_pairs'], 2)
        self.assertEqual(status['overlapping_pairs'], 1)
        self.assertEqual(status['overlap_ms_when_positive']['p50'], 80)
        self.assertEqual(status['streams_when_overlapping']['unknown'], 1)

    def test_missing_totals_zero_coverage_and_nearest_rank_tail(self):
        self.assertEqual(timing.distribution([None, 0, 20, None, 10]),
                         {'known': 3, 'missing': 2, 'p50': 10, 'p95': 20})
        self.assertEqual(timing.distribution([None]),
                         {'known': 0, 'missing': 1, 'p50': None, 'p95': None})
        self.assertEqual(timing.distribution(range(100))['p95'], 94)
        self.assertEqual(timing.total([None, None]), {'known': 0, 'missing': 2, 'sum': None})
        self.assertEqual(timing.total([0, None]), {'known': 1, 'missing': 1, 'sum': 0})
