"""The offline load report compares matched turns and keeps missing evidence visible."""
from collections import Counter
import json
from unittest import TestCase

from tests import queue_comparison as comparison


def sample(plan, elapsed=100):
    mode = plan['mode']
    waiting = 3 if mode in ('pending', 'reflect_queue') else 0
    active = mode in ('reflect', 'reflect_queue', 'improve')
    jobs = [dict(id=i, operation='improve' if mode == 'improve' else 'reflect',
                 state='running' if active and i == 0 else 'pending', done=True,
                 wait_ms=10, elapsed_ms=60, retries=0, tokens=4)
            for i in range(waiting + int(active))]
    return dict(**plan, source='local', provider='private-label', model='fixed',
                foreground=dict(completed=True, verified=True, first_ms=10, elapsed_ms=elapsed,
                                output_tokens=5, tokens=10, retries=0, overlap=active,
                                tools=int(plan['case'] == 'tool')), jobs=jobs)


class QueueComparisonTests(TestCase):
    def test_fixed_cases_keep_answers_out_of_tool_input(self):
        tasks = comparison.fixtures()
        self.assertEqual(list(tasks), list(comparison.CASES))
        self.assertTrue(tasks['short']['reference'].endswith('| Lyra | 27 |'))
        self.assertEqual(32, len(tasks['long']['reference'].splitlines()))
        self.assertTrue(tasks['long']['prompt'].endswith('Sample 1, count 3, group B'))
        self.assertNotIn('QF82', tasks['tool']['prompt'])
        self.assertEqual('QF82. Total 12.', tasks['tool']['reference'])

    def test_schedule_balances_positions_then_directed_neighbors(self):
        plan = list(comparison.plan(10))
        self.assertEqual(len(plan), 150)
        for case in ('short', 'long', 'tool'):
            rows = [r for r in plan if r['case'] == case]
            counts = Counter((r['position'], r['mode']) for r in rows[:25])
            self.assertEqual([1] * 25, sorted(counts.values()))
            edges = Counter((a['mode'], b['mode']) for a, b in zip(rows, rows[1:]) if a['block'] == b['block'])
            self.assertEqual([2] * 20, sorted(edges.values()))
        self.assertEqual(210, sum(1 + len(sample(r)['jobs']) for r in plan if r['block'] < 5))

    def test_pairs_by_block_instead_of_subtracting_marginal_medians(self):
        rows = [sample(p) for p in comparison.plan(5)]
        for row in rows:
            i = row['block']
            if row['mode'] == 'empty':
                row['foreground']['elapsed_ms'] = [100, 200, 300, 400, 500][i]
            if row['mode'] == 'reflect':
                row['foreground']['elapsed_ms'] = [110, 210, 900, 410, 100][i]
        report = comparison.summarize(rows, 5)
        stat = report['cases']['short']['reflect']['paired']['elapsed_ms']
        self.assertEqual((5, 10, -400, 600), (stat['n'], stat['median'], stat['min'], stat['max']))
        self.assertEqual(210, report['turns_planned'])
        self.assertNotIn('private-label', json.dumps(report))

    def test_incomplete_or_unmatched_turns_do_not_erase_charges_or_invent_zeros(self):
        rows = [sample(p) for p in comparison.plan(5) if p['case'] == 'tool']
        group = [r for r in rows if r['mode'] == 'reflect_queue']
        group[0]['foreground']['completed'] = False
        group[1]['foreground']['overlap'] = False
        group[2]['foreground']['tools'] = 0
        group[3]['foreground']['first_ms'] = None
        group[4]['jobs'][1].update(done=False, tokens=None, elapsed_ms=None)
        report = comparison.summarize(rows, 5)
        stat = report['cases']['tool']['reflect_queue']
        self.assertEqual((1, 2), (stat['incomplete'], stat['paired']['elapsed_ms']['n']))
        self.assertEqual(1, stat['paired']['first_ms']['n'])
        self.assertEqual((19, 20), (stat['done'], stat['jobs_planned']))
        self.assertEqual(4, stat['drained'])
        self.assertIsNone(stat['total_tokens'])
        self.assertEqual(50, stat['foreground_tokens'])
        self.assertEqual(5, report['cases']['long']['empty']['missing'])
        self.assertEqual('inconclusive', report['status'])

    def test_wrong_queue_shape_and_missing_controls_are_inconclusive(self):
        rows = [sample(p) for p in comparison.plan(1) if p['mode'] != 'empty']
        next(r for r in rows if r['case'] == 'short' and r['mode'] == 'pending')['jobs'].pop()
        report = comparison.summarize(rows, 1)
        self.assertEqual(0, report['cases']['short']['pending']['verified'])
        self.assertEqual(0, report['cases']['long']['reflect']['paired']['first_ms']['n'])
        self.assertEqual('inconclusive', report['status'])
        self.assertIsNone(report['cases']['short']['pending']['background_retries'])

    def test_partial_cost_includes_failed_and_incompletely_metered_trials(self):
        rows = [sample(p) for p in comparison.plan(5) if p['block'] != 3]
        trial = next(r for r in rows if r['case'] == 'short' and r['mode'] == 'reflect')
        trial['foreground'].update(completed=False, retries=1)
        trial['jobs'][0].update(tokens=None, retries=2)
        stat = comparison.summarize(rows, 5)['cases']['short']['reflect']
        self.assertEqual((1, 1, 3), (stat['missing'], stat['incomplete'], stat['verified']))
        self.assertIsNone(stat['foreground_tokens'])
        self.assertIsNone(stat['total_tokens'])
        self.assertEqual(dict(n=4, known=40), stat['partial']['foreground_tokens'])
        self.assertEqual(dict(n=7, known=52), stat['partial']['total_tokens'])
        self.assertEqual(dict(n=4, known=1), stat['partial']['foreground_retries'])
        self.assertEqual(dict(n=4, known=2), stat['partial']['background_retries'])

    def test_no_receipts_do_not_create_partial_zeros(self):
        report = comparison.summarize([], 5)
        stat = report['cases']['short']['pending']
        self.assertEqual('inconclusive', report['status'])
        self.assertEqual({}, stat['partial'])
        self.assertIsNone(stat['total_tokens'])

    def test_complete_rotation_and_uncertainty(self):
        rows = [sample(p) for p in comparison.plan(5)]
        report = comparison.summarize(rows, 5)
        stat = report['cases']['long']['reflect_queue']
        self.assertEqual('measured', report['status'])
        self.assertEqual(130, stat['total_tokens'])
        self.assertEqual((20, 5), (stat['done'], stat['drained']))
        self.assertEqual(50, stat['values']['output_per_s']['median'])
        self.assertEqual(16, stat['paired']['total_tokens']['median'])
        self.assertEqual([0, 0], stat['paired']['first_ms']['interval'])
        self.assertEqual(0.9375, stat['paired']['first_ms']['coverage'])
        self.assertEqual([1, 8], comparison.describe(range(10))['interval'])
        self.assertNotIn('interval', comparison.describe([5]))
        self.assertEqual('inconclusive', comparison.summarize(rows[:15], 1)['status'])

    def test_unconfirmed_job_and_failed_attempt_are_visible(self):
        rows = [sample(p) for p in comparison.plan(5)]
        job = next(r['jobs'][0] for r in rows if r['case'] == 'short' and r['mode'] == 'reflect')
        job.update(done=False, retries=1, elapsed_ms=None)
        report = comparison.summarize(rows, 5)
        stat = report['cases']['short']['reflect']
        self.assertEqual(4, stat['done'])
        self.assertEqual(4, stat['values']['queue_end_ms']['n'])
        self.assertEqual(1, stat['background_retries'])
        self.assertEqual(70, stat['total_tokens'])
        self.assertEqual('inconclusive', report['status'])

    def test_duration_cannot_be_shorter_than_wait(self):
        rows = [sample(p) for p in comparison.plan(1)]
        next(r['jobs'][0] for r in rows if r['jobs']).update(wait_ms=90)
        with self.assertRaises(ValueError):
            comparison.summarize(rows, 1)

    def test_an_extra_job_cannot_inflate_the_success_count(self):
        rows = [sample(p) for p in comparison.plan(1)]
        trial = next(r for r in rows if r['mode'] == 'reflect')
        trial['jobs'].append(dict(trial['jobs'][0], id=7))
        with self.assertRaises(ValueError):
            comparison.summarize(rows, 1)

    def test_out_of_plan_work_cannot_count_as_successful_drain(self):
        rows = [sample(p) for p in comparison.plan(5)]
        trial = next(r for r in rows if r['case'] == 'short' and r['mode'] == 'improve')
        trial['jobs'][0]['operation'] = 'reflect'
        report = comparison.summarize(rows, 5)
        stat = report['cases']['short']['improve']
        self.assertEqual('inconclusive', report['status'])
        self.assertEqual((4, 4), (stat['done'], stat['drained']))
        self.assertEqual(70, stat['total_tokens'])

    def test_differing_retries_and_missing_telemetry_stay_visible(self):
        rows = [sample(p) for p in comparison.plan(5)]
        trials = [r for r in rows if r['case'] == 'long' and r['mode'] == 'pending']
        trials[0]['foreground']['retries'] = 1
        trials[1]['jobs'][0]['retries'] = None
        report = comparison.summarize(rows, 5)
        stat = report['cases']['long']['pending']
        self.assertEqual('inconclusive', report['status'])
        self.assertEqual(1, stat['paired']['foreground_retries']['max'])
        self.assertEqual(4, stat['values']['background_retries']['n'])
        self.assertIsNone(stat['background_retries'])

    def test_missing_foreground_details_do_not_discard_observed_jobs(self):
        rows = [sample(p) for p in comparison.plan(5)]
        trial = next(r for r in rows if r['case'] == 'tool' and r['mode'] == 'reflect')
        trial['foreground'] = dict(completed=False)
        report = comparison.summarize(rows, 5)
        stat = report['cases']['tool']['reflect']
        self.assertEqual((4, 1, 5), (stat['verified'], stat['incomplete'], stat['drained']))
        self.assertEqual(5, stat['values']['queue_end_ms']['n'])
        self.assertIsNone(stat['total_tokens'])
        self.assertEqual('inconclusive', report['status'])

    def test_mixed_runs_and_invalid_identifiers_cannot_enter_the_report(self):
        for fault in ('provider', 'source', 'model', 'position', 'task', 'duplicate', 'time'):
            with self.subTest(fault=fault):
                rows = [sample(p) for p in comparison.plan(1)]
                if fault == 'task':
                    jobs = next(r['jobs'] for r in rows if len(r['jobs']) == 4)
                    jobs[-1]['id'] = jobs[0]['id']
                elif fault == 'duplicate':
                    rows.append(rows[0])
                elif fault == 'time':
                    rows[0]['foreground']['first_ms'] = float('nan')
                elif fault == 'position':
                    rows[0]['position'] = 4
                else:
                    rows[0][fault] = 'provider'
                with self.assertRaises(ValueError):
                    comparison.summarize(rows, 1)
