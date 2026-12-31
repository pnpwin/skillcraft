"""One read-only view of repair decisions for status, periodic JSON and HTML."""
import json
import unittest
from pathlib import Path

from scripts.utils import tree_hash

from scripts import learning_assessment, learning_curator
from tests import test_learning_repair_history as published
from tests import test_learning_repairs as repairs


class ProblemReportTests(unittest.TestCase):
    def fixture(self, *, repaired=False):
        case = published.RepairHistoryFixture() if repaired else repairs.RepairTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case.fixture if repaired else case
        return case

    def status(self):
        db = self.case.db
        before = db.total_changes
        result = learning_assessment.current_assessment(db, self.case.config)['problem_history']
        self.assertEqual(db.total_changes, before)
        self.assertIn('overview', result)
        return result

    def periodic(self, review_id=1):
        report = self.case.review(review_id)
        html = Path(report['report_html'])
        self.assertIn('problem_history', report)
        history = report['problem_history']
        self.assertEqual(json.loads(html.with_suffix('.json').read_bytes())['problem_history'], history)
        self.assertNotIn('attempt_id', json.dumps(history))
        return history, html.read_text()

    def test_queue_is_visible_in_the_review_that_enqueued_it(self):
        c = self.fixture()
        c.repeated()
        history, html = self.periodic()
        row, = history['overview']
        self.assertEqual(row['job'], {'status': 'pending', 'queue_id': c.pending()[0]['id']})
        self.assertEqual(row['version'], row['current_version'])
        self.assertEqual(row['current_version'], tree_hash(c.skill))
        self.assertEqual(row['basis'], ['repeated_problem'])
        self.assertEqual(row['decision'], 'confirmed')
        self.assertEqual(history['waiting'], [])
        self.assertIn(row['problem_id'][:12], html)
        self.assertIn('pending', html)
        self.assertEqual(self.status()['overview'][0]['job'], row['job'])

    def test_empty_batch_still_reports_a_problem_needing_data(self):
        c = self.fixture()
        c.fact('first', 'failure')
        c.review()
        history, html = self.periodic(2)
        row, = history['overview']
        self.assertEqual(row['basis'], ['independently_checked_failure'])
        reason, = history['waiting']
        self.assertEqual((reason['problem_id'], reason['kind'], reason['reason']),
                         (row['problem_id'], 'data', 'needs_instruction_or_verified_repair'))
        self.assertEqual(history['waiting'], self.status()['waiting'])
        self.assertIn('Waiting', html)
        self.assertIn('needs_instruction_or_verified_repair', html)
        self.assertNotIn('comparison', json.dumps(history['waiting']))

    def test_weak_signal_is_not_a_repair_or_an_ab_request(self):
        c = self.fixture()
        c.fact('one')
        history = self.status()
        row, = history['overview']
        self.assertEqual(row['decision'], 'monitoring')
        self.assertFalse(row['persisted'])
        self.assertEqual(row['age_seconds'], 0)
        self.assertEqual(history['waiting'][0]['reason'], 'independent_confirmation')
        self.assertIsNone(row.get('repair_version'))

    def test_pin_and_later_unpin_refresh_the_wait(self):
        c = self.fixture()
        c.repeated()
        learning_curator.pin(root=c.project, skill='ledger', source='.agents/skills/ledger')
        history, html = self.periodic()
        self.assertIn('pinned', html)
        self.assertEqual(history['waiting'][0]['kind'], 'permission')
        self.assertIn('pinned', [w['reason'] for w in self.status()['waiting']])
        learning_curator.unpin(root=c.project, skill='ledger')
        self.assertEqual(self.periodic(2)[0]['waiting'], [])

    def lesson(self, *, draft=True):
        c = self.fixture()
        c.repeated()
        c.review()
        calls = []
        with c.respond(calls, draft=draft):
            c.run_item(c.pending()[0])
        self.assertEqual(len(calls), 1)
        return c

    def test_delivery_is_not_publication_and_the_private_draft_is_not_copied(self):
        c = self.lesson()
        history, html = self.periodic(2)
        row, = history['overview']
        self.assertEqual(row['job']['status'], 'done')
        self.assertEqual(row['decision'], 'awaiting_checks')
        self.assertEqual(row['candidate_id'], c.db.execute('SELECT candidate_id FROM learning_lessons').fetchone()[0])
        self.assertIsNone(row.get('repair_version'))
        self.assertEqual(history['waiting'][0]['kind'], 'permission')
        self.assertEqual(history['waiting'], self.status()['waiting'])
        self.assertNotIn('Always include every invoice', json.dumps(history) + html)

    def test_explicit_decision_not_to_draft_is_not_a_missing_permission(self):
        self.lesson(draft=False)
        history = self.status()
        row, = history['overview']
        self.assertEqual(row['decision'], 'nothing_to_save')
        self.assertEqual(row['job']['status'], 'done')
        self.assertEqual(history['waiting'], [])

    def test_only_a_bound_inferred_draft_needs_the_disabled_comparison(self):
        c = self.lesson()
        c.db.execute("""UPDATE learning_lessons SET lesson=json_set(lesson,
            '$.experience_hypothesis',json('true'),'$.verification_status','awaiting_review')""")
        self.assertEqual(self.status()['waiting'][0]['kind'], 'ab')
        self.assertFalse(c.config['automation']['ab_before_apply'])
        c.db.execute("""UPDATE learning_lessons SET lesson=json_set(lesson,'$.problem.queue_id',999)""")
        row, = self.status()['overview']
        self.assertNotIn('candidate_id', row)
        self.assertNotEqual(row['decision'], 'awaiting_review')

    def test_publication_links_the_original_basis_and_waits_for_evidence(self):
        c = self.fixture(repaired=True)
        status = self.status()
        row, = status['overview']
        self.assertEqual(row['decision'], 'awaiting_use')
        self.assertEqual(row['basis'], ['repeated_problem'])
        self.assertEqual(row['version'], c.known['version'])
        self.assertEqual(row['job']['queue_id'], c.published['lesson']['problem']['queue_id'])
        self.assertEqual(row['repair_version'], row['current_version'])
        self.assertEqual(row['publication_id'], c.event['event_id'])
        self.assertEqual(row['results']['total'], 0)
        self.assertEqual(status['waiting'][0]['reason'], 'independent_use')
        self.assertNotIn('excluded_inputs', json.dumps(row))

    def test_independent_results_match_in_json_html_and_status_then_late_correction(self):
        c = self.fixture(repaired=True)
        c.checked('fresh')
        history, html = self.periodic(2)
        row, = history['overview']
        self.assertEqual(row['decision'], 'observed')
        self.assertEqual(row['results']['success'], 1)
        self.assertEqual(row['results']['total'], 1)
        self.assertEqual(row['incremental_benefit'], 'not_established')
        self.assertEqual(history['waiting'], [])
        for token in ('repeated_problem', 'observed', '1/1', row['version'][:12], c.version[:12], 'not_established'):
            self.assertIn(token, html)
        self.assertEqual(row['results'], self.status()['overview'][0]['results'])
        c.checked('fresh-again', 'correction', value='fresh')
        current = self.status()['overview']
        old, = [item for item in current if item['problem_id'] == row['problem_id']]
        self.assertEqual(old['decision'], 'recurring')
        self.assertEqual(old['results']['success'], 0)
        self.assertEqual(old['results']['total'], 1)
        self.assertEqual(old['results']['correction'], 1)
        self.assertFalse(c.fixture.pending())

    def test_owner_edit_is_a_distinct_live_version(self):
        c = self.fixture(repaired=True)
        c.checked('fresh')
        c.fixture.review(2)
        c.fixture.manifest.write_text(c.fixture.manifest.read_text() + 'Manual edit.\n')
        history = self.status()
        row, = history['overview']
        self.assertEqual(row['current_version'], tree_hash(c.fixture.skill))
        self.assertNotEqual(row['current_version'], row['repair_version'])
        self.assertEqual(row['decision'], 'superseded')
        self.assertEqual(row['results']['total'], 0)
        self.assertEqual(history['waiting'], [])

    def test_withdrawal_clears_an_obsolete_wait(self):
        c = self.fixture()
        c.fact('first', 'failure')
        c.review()
        c.db.execute('DELETE FROM observations')
        c.db.commit()
        history, _ = self.periodic(2)
        self.assertEqual(history['overview'][0]['decision'], 'withdrawn')
        self.assertEqual(history['waiting'], [])

    def test_new_pin_after_queueing_is_visible_without_modifying_delivery(self):
        c = self.fixture()
        c.repeated()
        c.review()
        learning_curator.pin(root=c.project, skill='ledger', source='.agents/skills/ledger')
        result = self.status()
        self.assertEqual(result['overview'][0]['job']['status'], 'pending')
        self.assertEqual(len(result['waiting']), 1)
        self.assertEqual(result['waiting'][0]['reason'], 'pinned')
        self.assertEqual(len(c.pending()), 1)
        learning_curator.unpin(root=c.project, skill='ledger')
        self.assertEqual(self.status()['waiting'], [])

    def test_new_background_denial_is_visible_before_the_next_worker(self):
        c = self.fixture()
        c.repeated()
        c.review()
        c.rules['permissions'] = {'background': False}
        c.enable()
        result = self.status()
        self.assertEqual(len(result['waiting']), 1)
        self.assertEqual(result['waiting'][0]['kind'], 'permission')
        self.assertEqual(result['waiting'][0]['reason'], 'improvement_disabled')
        self.assertEqual(len(c.pending()), 1)

    def test_later_review_preserves_the_last_matching_independent_decision(self):
        from scripts import learning_periodic_schedule, learning_repairs

        c = self.fixture()
        c.fact('first', 'failure')
        report = c.review()
        item, = report['items']
        item.update(problem=learning_repairs.reference(c.problem()), status='qualified', candidate_id='periodic-example')
        learning_periodic_schedule.mark_handled(c.db, 1, c.config, report)
        c.db.commit()
        result = self.status()
        self.assertEqual(result['overview'][0]['decision'], 'qualified')
        self.assertEqual(result['waiting'][0]['reason'], 'publication_disabled')
        self.assertEqual(self.periodic(2)[0]['overview'][0]['decision'], 'qualified')
        item['problem']['evidence_hash'] = '0' * 64
        c.db.execute('UPDATE periodic_review_batches SET report=? WHERE id=1', (json.dumps({'items': [item]}),))
        self.assertNotIn('candidate_id', self.status()['overview'][0])

    def test_observed_repair_and_new_problem_are_linked_after_recurrence(self):
        c = self.fixture(repaired=True)
        c.checked('next-1', 'correction')
        c.checked('next-2', 'correction')
        history = self.status()
        parent, = [r for r in history['overview'] if r['version'] == c.known['version']]
        successor, = [r for r in history['overview'] if r['version'] == c.version]
        self.assertEqual(parent['decision'], 'recurring')
        self.assertEqual(successor['previous_problem_id'], parent['problem_id'])
        self.assertEqual(parent['results']['correction'], 2)
        self.assertEqual(successor['decision'], 'confirmed')

    def test_history_html_quotes_labels_and_excludes_lesson_prose(self):
        c = self.lesson()
        c.db.execute("""UPDATE learning_lessons SET lesson=json_set(lesson, '$.verification_reason', 'private note')""")
        result = self.status()
        from scripts import learning_problem_report

        result['overview'][0]['name'] = 'report <v2> & notes'
        html = learning_problem_report.html(result)
        self.assertIn('report &lt;v2&gt; &amp; notes', html)
        self.assertNotIn('private note', html + json.dumps(result))

    def late_failure(self, *, during_curator):
        from unittest.mock import patch

        from scripts import learning_library, learning_periodic

        c = self.fixture()
        module, name = (learning_library, 'maintain') if during_curator else (learning_periodic, '_review_evidence')
        original = getattr(module, name)

        def deliver(*args, **kwargs):
            c.fact('checked-late', 'failure')
            return original(*args, **kwargs)

        with patch.object(module, name, side_effect=deliver):
            result, _ = self.periodic()
        self.assertEqual(len(result['overview']), 1)
        row, = result['overview']
        self.assertEqual(row['decision'], 'confirmed')
        self.assertEqual(row['basis'], ['independently_checked_failure'])
        self.assertEqual(row['job'], {'status': 'pending_review'})
        self.assertFalse(row['persisted'])
        self.assertEqual(row['problem_id'], self.status()['overview'][0]['problem_id'])
        self.assertFalse(c.pending())

    def test_first_signal_arrives_during_the_review(self):
        self.late_failure(during_curator=False)

    def test_first_signal_arrives_during_curator(self):
        self.late_failure(during_curator=True)

    def test_reopening_with_changed_rules_drops_the_old_overview(self):
        c = self.fixture()
        c.fact('first', 'failure')
        original = c.review()
        c.rules['continuous_learning']['detect_regressions'] = False
        c.enable()
        report = c.review()
        self.assertEqual(report['status'], 'stale_policy')
        self.assertEqual(original['items'], report['items'])
        self.assertNotIn('problem_history', report)
        page = Path(report['report_html'])
        self.assertNotIn('Problem history', page.read_text())
        self.assertNotIn('problem_history', json.loads(page.with_suffix('.json').read_bytes()))
        self.assertEqual(self.status()['status'], 'disabled')

    def test_pin_after_delivery_blocks_an_unpublished_draft(self):
        c = self.lesson()
        c.rules['auto_apply'] = True
        c.enable()
        learning_curator.pin(root=c.project, skill='ledger', source='.agents/skills/ledger')
        result = self.status()
        self.assertEqual(result['overview'][0]['job']['status'], 'done')
        self.assertEqual(result['waiting'][0]['reason'], 'pinned')

    def test_incomplete_periodic_comparison_is_reported_as_such(self):
        c = self.fixture()
        c.fact('first', 'failure')
        c.review()
        self.status()
        from scripts import learning_problem_report, learning_problems, learning_repairs

        problem = c.problem()
        item = {'problem': learning_repairs.reference(problem), 'status': 'awaiting_checks', 'ab': 'incomplete',
                'candidate_id': 'periodic-example', 'finished': True}
        history = learning_problems.status(c.db, c.config)
        for status in ('awaiting_checks', 'incomplete_candidate'):
            item['status'] = status
            result = learning_problem_report.summary(c.db, c.config, history, items=[item])
            self.assertEqual(result['waiting'][0]['kind'], 'ab')
            self.assertEqual(result['waiting'][0]['reason'], 'incomplete_comparison')
            item.pop('ab', None)

    def test_periodic_decisions_do_not_inherit_the_reflect_queue_wait(self):
        c = self.fixture()
        c.fact('first', 'failure')
        c.review()
        self.status()
        from scripts import learning_problem_report, learning_problems, learning_repairs

        c.config['automation'].update(reflect=False, auto_apply=False)
        item = {'problem': learning_repairs.reference(c.problem()), 'finished': True}
        history = learning_problems.status(c.db, c.config)
        for status, expected in [('deferred_budget', ['attempt_budget']), ('no_change', []),
                                 ('qualified', ['publication_disabled']), ('no_independent_gain', [])]:
            with self.subTest(status=status):
                if status in ('qualified', 'no_independent_gain'):
                    item['candidate_id'] = 'periodic-example'
                result = learning_problem_report.summary(c.db, c.config, history, items=[dict(item, status=status)])
                self.assertEqual(result['overview'][0]['decision'], status)
                self.assertEqual([wait['reason'] for wait in result['waiting']], expected)

        c.config['automation']['auto_apply'] = True
        learning_curator.pin(root=c.project, skill='ledger', source='.agents/skills/ledger')
        item['status'] = 'qualified'
        result = learning_problem_report.summary(c.db, c.config, history, items=[item])
        self.assertEqual(result['waiting'][0]['reason'], 'pinned')
        c.config['automation']['periodic_review']['mode'] = 'audit'
        result = learning_problem_report.summary(c.db, c.config, history, items=[item])
        self.assertEqual(result['waiting'][0]['reason'], 'improvement_disabled')
