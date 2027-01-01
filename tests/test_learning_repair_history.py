"""Recheck a catalog-confirmed repair using independent outcomes, never the training response."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import learning, learning_after_turn, learning_batch, learning_problems
from scripts.learning_observations import write_observation
from scripts.utils import tree_hash, write_json
from tests import test_learning_repairs as fixtures


class RepairHistoryFixture(unittest.TestCase):
    passing_control = False
    publication_options = {}

    def setUp(self):
        c = self.fixture = fixtures.RepairTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.db, self.config = c.db, c.config
        self.original = c.fact

        def fact(session, kind='correction', **kwargs):
            if self.passing_control and session == 'owner':
                self.checked('control-before', 'success')
            return self.checked(session, kind, **kwargs)

        with patch.object(c, 'fact', side_effect=fact):
            c.publication(**self.publication_options)
        self.config = c.config
        self.known = json.loads(self.db.execute("SELECT record FROM learning_problems").fetchone()[0])
        self.assertEqual(self.known['state'], 'confirmed')
        self.published, _ = learning.staged_candidates(c.state, limit=None, publication_times=True)
        self.version = tree_hash(c.skill)
        self.assertEqual(self.version, self.published['candidate_hash'])
        self.candidate = c.state / 'candidates' / self.published['id'] / 'candidate.json'
        self.event = json.loads(self.candidate.read_text())['publication']
        self.assertTrue(self.published['catalog']['verified'])

    def checked(self, session, kind='success', *, teach=True, family='invoice-check', client='codex_cli',
                value=None, alias=None, offset=10):
        row = self.original(session, kind, teach=teach)
        pair = ('codex', session, 'first')
        version = tree_hash(self.fixture.skill)
        data = {'family': family, 'input': value or session, 'checks': ['verified']}
        if alias:
            data['normalized_body'] = alias
        receipt = {'bindings': {'ledger': version}, 'tools': 'proof', 'writer': 'write-event',
                   'events': ['write-event'], 'corrected': kind == 'correction', 'result': data}
        self.db.execute('INSERT INTO task_checks VALUES (?,?,?,?,?,?,?)',
                        (*pair, 'policy', '{}', 'verified', json.dumps(receipt)))
        versions = learning.staged_candidates(self.fixture.state, limit=None, publication_times=True)
        end = versions[0]['publication_ms'][1] if versions else 0
        stamp = end + offset if offset is not None else None
        self.db.execute('''UPDATE outcome_attempts SET started_at_ms=?,finished_at_ms=?,client=?
            WHERE answer_seq=(SELECT seq FROM messages WHERE harness=? AND session=? AND turn=? AND role='assistant')''',
                        (stamp, stamp, client, *pair))
        self.db.commit()
        return row

    def rows(self, *, write=False):
        result = (learning_problems.reconcile if write else learning_problems.status)(self.db, self.config)
        return {p['version']: p for p in result['problems']}

    def repair(self, expected, *, write=False):
        problem = self.rows(write=write)[self.known['version']]
        self.assertIn('repair', problem)
        result = problem['repair']
        self.assertEqual(result['status'], expected)
        self.assertEqual(result['version'], self.version)
        self.assertEqual(result['candidate_id'], self.published['id'])
        self.assertEqual(result['publication_id'], self.event['event_id'])
        self.assertEqual(result['source_id'], self.known['source_id'])
        self.assertEqual(result['evidence_hash'], self.known['evidence_hash'])
        return result

    def scheduled(self):
        self.db.execute("UPDATE learning_automation_schedule SET last_started_at='2000-01-01T00:00:00Z'")
        self.db.commit()
        return learning_batch.run_batch(self.config, self.db, update=self.fail)


class MixedRepairHistoryTests(RepairHistoryFixture):
    passing_control = True

    def test_passing_input_already_checked_on_predecessor_is_not_new(self):
        self.checked('control-again', value='control-before')
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])
        self.checked('genuinely-fresh')
        self.assertEqual(len(self.repair('observed')['evidence']), 1)

    def positive_receipt(self, session, value):
        row = self.checked(session, 'success', value=value)
        details = dict(review_turn='later', prompt='List each invoice in the selected report.',
                       answer='Every invoice.', check={'type': 'contains', 'value': 'invoice'})
        self.db.execute("UPDATE observations SET excerpt=?, details=? WHERE id=?",
                        ('I verified it works. Every invoice was included in the report.',
                         json.dumps(details), row['id']))
        self.db.commit()
        return row

    def test_confirming_a_training_copy_does_not_repeat_scheduled_reflect(self):
        row = self.positive_receipt('copied', 'owner')
        self.repair('awaiting_use', write=True)
        calls = []
        with self.fixture.respond(calls, draft=False):
            self.scheduled()
        self.assertFalse(calls)
        self.assertIn(row['id'], self.repair('awaiting_use')['withheld_observation_ids'])

    def test_only_the_new_confirmation_remains_eligible_after_a_copy(self):
        self.positive_receipt('copied', 'owner')
        fresh = self.positive_receipt('separate', 'new')
        self.repair('observed', write=True)
        calls = []
        with self.fixture.respond(calls, draft=False):
            self.scheduled()
        self.assertEqual([[t['id'] for t in c['turns']] for c in calls], [[fresh['id']]])

    def test_periodic_feedback_does_not_queue_an_approved_training_copy(self):
        self.positive_receipt('copied', 'owner')
        self.fixture.review(2)
        self.assertFalse(self.fixture.pending())

    def test_duplicates_cannot_raise_periodic_risk_but_fresh_recurrence_can(self):
        for source in ('owner', 'support'):
            self.checked('copy-of-' + source, 'correction', value=source)
        first, = self.fixture.review(2)['items']
        self.assertFalse(first['outcomes']['risk'])
        self.assertFalse(first['reflect_queue']['eligible'])
        self.checked('new-a', 'correction')
        self.checked('new-b', 'correction')
        second, = self.fixture.review(3)['items']
        self.assertTrue(second['outcomes']['risk'])
        self.assertEqual(second['reflect_queue']['eligible'], 2)

    def test_bounded_periodic_cohort_holds_back_legacy_evidence_copies(self):
        from scripts import learning_periodic

        for i in range(24):
            row = self.checked(f'copy-{i}', 'correction', value='owner')
            self.db.execute("UPDATE observations SET case_id='train' WHERE id=?", (row['id'],))
            self.fixture.mirror([self.db.execute('SELECT * FROM observations WHERE id=?', (row['id'],)).fetchone()])
        evidence = learning_periodic._evidence(self.db, self.config, 'ledger', self.version)
        self.assertEqual(len(evidence), 24)
        self.assertTrue(all(item['id'].startswith('evidence:') for item in evidence))
        self.repair('awaiting_use', write=True)
        with patch.object(learning_periodic, 'permits', return_value=True):
            plans = learning_periodic._plans(self.config, self.db, self.config['automation']['periodic_review'])
        entry, = [p for p in plans if p['name'] == 'ledger']
        self.assertFalse(entry['evidence'])
        self.assertIn('train', entry['handled_cases'])

    def test_audit_and_improvement_exclude_the_same_training_copies(self):
        for source in ('owner', 'support'):
            self.checked('duplicate-' + source, 'correction', value=source)
        self.repair('awaiting_use', write=True)
        self.fixture.rules.update(periodic_review={'enabled': True, 'mode': 'audit'})
        self.fixture.enable()
        self.config = self.fixture.config
        entry, = self.fixture.review(2)['items']
        self.assertFalse(entry['outcomes']['risk'])
        self.assertNotIn('problem', entry)
        self.assertEqual(entry['signal_count'], 0)
        self.assertFalse(self.fixture.pending())

    def late_task_check(self, *, during_audit, related=True):
        from scripts import learning_periodic as periodic

        row = self.checked('late-check-copy', 'correction', value='owner' if related else 'separate',
                           family='invoice-check' if related else 'currency-check')
        self.db.execute("UPDATE observations SET case_id='train' WHERE id=?", (row['id'],))
        receipt = self.db.execute("SELECT * FROM task_checks WHERE session='late-check-copy'").fetchone()
        self.db.execute("DELETE FROM task_checks WHERE session='late-check-copy'")
        self.db.commit()
        self.fixture.rules.update(ab_before_apply=True)
        self.fixture.enable()
        self.config = self.fixture.config
        cases = dict(train=[{'id': 'train', 'prompt': 'Compare two invoices.'}], holdout=[])

        def deliver():
            self.db.execute("INSERT INTO task_checks VALUES (?,?,?,?,?,?,?)", tuple(receipt))
            self.db.commit()
            withheld = self.repair('awaiting_use')['withheld_observation_ids']
            self.assertEqual(row['id'] in withheld, related)

        def evaluate(*args, **kwargs):
            if during_audit:
                deliver()
            failed = dict(case_id='train', deterministic=True, active_passes=0, baseline_passes=0)
            return dict(complete=True, resources=dict(model_runs=0, tokens={'total': 0}),
                        comparisons={'without_skill': dict(checks=[failed], paired=1, expected=1)})

        requests = []

        def prepare(config, entry, options, settings, policy, current, live, train, signals, key, folder, guard, *, db):
            if not during_audit:
                deliver()
            guard()
            requests.append(signals)

        with (patch.object(periodic, 'review_inputs', return_value=(cases, {})),
              patch.object(periodic, '_cached_evaluation', side_effect=evaluate) as audit,
              patch.object(periodic, '_draft', side_effect=prepare) as draft):
            item, = periodic.run_review(self.config, self.db, 2)['items']
        audit.assert_called_once()
        return item, draft.call_count, requests

    def test_late_task_check_retires_frozen_signal_before_optimizer(self):
        item, drafts, requests = self.late_task_check(during_audit=True)
        self.assertEqual((drafts, requests), (0, []))
        self.assertEqual(item['status'], 'audited', item.get('reason'))
        self.assertIn('no longer eligible', item['reason'])

    def test_last_check_rejects_reuse_after_the_audit(self):
        item, drafts, requests = self.late_task_check(during_audit=False)
        self.assertEqual((drafts, requests), (1, []))
        self.assertEqual(item['status'], 'blocked')
        self.assertIn('no longer eligible', item['reason'])

    def test_other_family_is_still_available_after_late_receipt(self):
        item, drafts, requests = self.late_task_check(during_audit=True, related=False)
        self.assertEqual((drafts, len(requests)), (1, 1))
        self.assertIn('train', requests[0])
        self.assertEqual(item['status'], 'no_change', item.get('reason'))

    def late_copy(self, *, related=True):
        row = self.checked('late-copy', 'correction', value='owner' if related else 'other',
                           family='invoice-check' if related else 'amount-check')
        receipt = self.db.execute("SELECT * FROM task_checks WHERE session='late-copy'").fetchone()
        self.db.execute("DELETE FROM task_checks WHERE session='late-copy'")
        self.db.commit()

        def deliver():
            with learning.connection(self.config) as writer:
                writer.execute('INSERT INTO task_checks VALUES (?,?,?,?,?,?,?)', tuple(receipt))
                writer.commit()
            self.assertEqual(row['id'] in self.repair('awaiting_use')['withheld_observation_ids'], related)
        return row, deliver

    def ordinary_reflect(self, *, related=True, early=False):
        from scripts import learning_reflection

        row, deliver = self.late_copy(related=related)
        if early:
            delivery, = learning_after_turn.enqueue_observations(self.db, [row])
            self.db.commit()
        original = learning_reflection.reflect

        def before_reflect(*args, **kwargs):
            deliver()
            return original(*args, **kwargs)

        calls = []
        with (self.fixture.respond(calls, draft=False),
              patch.object(learning_reflection, 'reflect', side_effect=before_reflect) as launch):
            if early:
                self.fixture.run_item(delivery)
            else:
                self.scheduled()
        launch.assert_called_once()
        return [r['id'] for call in calls for r in call['turns']]

    def test_scheduled_reflect_rechecks_an_ordinary_late_copy(self):
        self.assertEqual(self.ordinary_reflect(), [])

    def test_early_reflect_rechecks_an_ordinary_late_copy(self):
        self.assertEqual(self.ordinary_reflect(early=True), [])

    def test_an_unrelated_ordinary_lesson_remains_available(self):
        self.assertEqual(len(self.ordinary_reflect(related=False)), 1)

    def test_late_receipt_excludes_same_work_from_scheduled_optimizer(self):
        from scripts.learning_worker import _scheduled_training_evidence

        row, deliver = self.late_copy()
        self.fixture.mirror([row])
        rows = self.db.execute('SELECT * FROM evidence WHERE session=?', (row['session'],)).fetchall()
        self.assertEqual(len(_scheduled_training_evidence(self.config, self.db, rows)), 1)
        deliver()
        self.assertEqual(_scheduled_training_evidence(self.config, self.db, rows), [])

    def test_late_copy_cannot_return_as_a_plain_regression_fallback(self):
        from scripts import learning_periodic as periodic

        self.fixture.rules.update(ab_before_apply=True, continuous_learning={'rollback_on_regression': False})
        self.fixture.enable()
        self.config = self.fixture.config
        cases = dict(train=[{'id': 'train', 'prompt': 'Compare two invoices.'}], holdout=[])

        def evaluate(*args, **kwargs):
            row = self.checked('added-during-audit', 'correction', value='owner')
            self.db.execute("UPDATE observations SET case_id='train' WHERE id=?", (row['id'],))
            self.db.commit()
            self.assertIn(row['id'], self.repair('awaiting_use')['withheld_observation_ids'])
            failed = dict(case_id='train', check='literal', deterministic=True, protected=False,
                          active_passes=0, baseline_passes=kwargs['repeats'])
            return dict(complete=True, resources=dict(model_runs=0, tokens={'total': 0}),
                        comparisons={'previous_skill': dict(checks=[failed], paired=1, expected=1)})

        with (patch.object(periodic, 'review_inputs', return_value=(cases, {})),
              patch.object(periodic, '_cached_evaluation', side_effect=evaluate) as audit,
              patch.object(periodic, '_draft', return_value=None) as draft):
            item, = periodic.run_review(self.config, self.db, 2)['items']
        audit.assert_called_once()
        draft.assert_not_called()
        self.assertEqual(item['status'], 'audited', item.get('reason'))
        self.assertIn('no longer eligible', item['reason'])

    def test_receipt_delivered_after_reflect_preparation_stops_model_admission(self):
        from scripts import runtime

        _, deliver = self.late_copy()
        requests = []

        def send(*args, **kwargs):
            deliver()
            runtime.require_model_consent()
            requests.append(1)
            return {'status': 'preflight_error'}

        with patch.object(runtime, 'run_model', side_effect=send) as attempt:
            self.scheduled()
        attempt.assert_called_once()
        self.assertFalse(requests)

    def test_receipt_delivered_inside_periodic_runner_stops_model_admission(self):
        from scripts import learning_periodic as periodic, runtime

        row, deliver = self.late_copy()
        self.db.execute("UPDATE observations SET case_id='train' WHERE id=?", (row['id'],))
        self.db.commit()
        self.fixture.rules.update(ab_before_apply=True)
        self.fixture.enable()
        self.config = self.fixture.config
        cases = dict(train=[{'id': 'train', 'prompt': 'Compare two invoices.'}], holdout=[])
        failed = dict(case_id='train', deterministic=True, active_passes=0, baseline_passes=0)
        audit = dict(complete=True, resources=dict(model_runs=0, tokens={'total': 0}),
                     comparisons={'without_skill': dict(checks=[failed], paired=1, expected=1)})
        requests = []

        def send(*args, **kwargs):
            deliver()
            runtime.require_model_consent()
            requests.append(1)
            return {'status': 'preflight_error'}

        with (patch.object(periodic, 'review_inputs', return_value=(cases, {})),
              patch.object(periodic, '_cached_evaluation', return_value=audit),
              patch.object(periodic, 'approved_runner'),
              patch.object(periodic, 'run_model', side_effect=send) as attempt):
            item, = periodic.run_review(self.config, self.db, 2)['items']
        self.assertEqual(attempt.call_count, 1, item.get('reason'))
        self.assertFalse(requests)
        self.assertIn('no longer eligible', item['reason'])

    def test_mixed_ordinary_topic_leaves_unaffected_rows_for_the_next_batch(self):
        from scripts import learning_reflection

        _, deliver = self.late_copy()
        fresh = self.checked('unrelated-receipt', 'correction', family='currency-check')
        original = learning_reflection.reflect

        def before_reflect(*args, **kwargs):
            deliver()
            return original(*args, **kwargs)

        calls = []
        with self.fixture.respond(calls, draft=False):
            with patch.object(learning_reflection, 'reflect', side_effect=before_reflect):
                self.scheduled()
            self.assertFalse(calls)
            self.scheduled()
        self.assertEqual([[r['id'] for r in c['turns']] for c in calls], [[fresh['id']]])

    def test_late_confirmation_needs_a_budgeted_repair_instead_of_an_ordinary_call(self):
        from scripts import learning_reflection

        self.checked('first-fresh', 'correction', teach=False)
        self.checked('another-fresh', 'correction')
        receipt = self.db.execute("SELECT * FROM task_checks WHERE session='another-fresh'").fetchone()
        self.db.execute("DELETE FROM task_checks WHERE session='another-fresh'")
        for i in range(learning_after_turn.MAX_ATTEMPTS_PER_WINDOW):
            self.db.execute("INSERT OR IGNORE INTO after_turn_attempts VALUES(?,?,?)",
                            (f'prior-{i}', learning_after_turn._stamp(None), 1))
        self.db.commit()
        original = learning_reflection.reflect

        def before_reflect(*args, **kwargs):
            with learning.connection(self.config) as writer:
                writer.execute('INSERT INTO task_checks VALUES (?,?,?,?,?,?,?)', tuple(receipt))
                writer.commit()
            self.assertEqual(self.rows()[self.version]['state'], 'confirmed')
            return original(*args, **kwargs)

        calls = []
        with self.fixture.respond(calls, draft=False):
            with patch.object(learning_reflection, 'reflect', side_effect=before_reflect) as launch:
                self.scheduled()
            launch.assert_called_once()
            self.assertFalse(calls)
            self.db.execute("DELETE FROM after_turn_attempts WHERE witness LIKE 'prior-%'")
            self.db.commit()
            self.scheduled()
        self.assertEqual(len(calls), 1)
        self.assertIn('repair', calls[0])

    def overlapping_checks(self, copied, *, teach=True):
        fresh = self.checked('separate', 'correction', family='totals-check', teach=teach)
        for row, literal in ((copied, 'Only the old input'), (fresh, 'Check the totals')):
            details = json.loads(row['details'])
            if 'check' in details:
                details['check'].update(text='Check the result', file='result.txt', value=literal)
            self.db.execute('UPDATE observations SET details=?, independent=? WHERE id=?',
                            (json.dumps(details), 'prompt:report', row['id']))
        self.db.commit()
        self.fixture.mirror(self.db.execute("SELECT * FROM observations WHERE id IN (?,?) ORDER BY id",
                                            (copied['id'], fresh['id'])).fetchall())
        return self.db.execute("SELECT * FROM evidence WHERE version=? ORDER BY id", (self.version,)).fetchall()

    def scheduled_checks(self, rows, *, before_send=None):
        from scripts import learning_worker, runtime

        requests = []

        def send(prompt, *args, **kwargs):
            if before_send:
                before_send()
            runtime.require_model_consent()
            requests.append(json.loads(prompt.split('\n', 1)[1])['training_checks'])
            return {'status': 'preflight_error'}

        with patch.object(learning_worker, 'run_model', side_effect=send) as attempt:
            result = learning_worker.scheduled_revision(
                self.config, self.db, 'ledger', self.config['skills']['ledger'], rows, 102)
        return requests, attempt.call_count, result

    def test_scheduled_checks_select_the_fresh_case_with_an_identical_prompt(self):
        rows = self.overlapping_checks(self.checked('copy', 'correction', value='owner'))
        requests, _, result = self.scheduled_checks(rows)
        self.assertEqual(len(requests), 1, result)
        self.assertEqual([case['checks'][0]['value'] for case in requests[0]], ['Check the totals'])

    def test_scheduled_training_cannot_borrow_a_check_from_a_reserved_input(self):
        rows = self.overlapping_checks(self.checked('copy', 'correction', value='owner'), teach=False)
        requests, attempts, result = self.scheduled_checks(rows)
        self.assertEqual((attempts, requests, result['status']), (0, [], 'awaiting_checks'))

    def test_late_check_revalidates_the_session_case_separately_from_the_note(self):
        copied, deliver = self.late_copy()
        rows = self.overlapping_checks(copied)
        fresh, = [r for r in rows if r['session'] == 'separate']
        requests, attempts, result = self.scheduled_checks([fresh], before_send=deliver)
        self.assertEqual(attempts, 1, result)
        self.assertFalse(requests)

    def test_predecessor_pass_cannot_promote_copied_feedback(self):
        self.checked('replayed-owner', 'correction', value='owner')
        self.checked('fresh-one', 'correction')
        self.assertEqual(len(self.repair('recurring', write=True)['evidence']), 1)
        self.assertEqual(self.rows()[self.version]['state'], 'monitoring')
        self.fixture.review(2)
        self.assertFalse(self.fixture.pending())
        self.checked('fresh-two', 'correction')
        self.fixture.review(3)
        queued, = self.fixture.pending()
        self.assertEqual([r[0] for r in self.db.execute(
            "SELECT session FROM observations WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
            (queued['row_ids'],))], ['fresh-one', 'fresh-two'])

    def test_scheduled_copies_are_not_an_ordinary_topic(self):
        self.checked('replayed-owner', 'correction', value='owner')
        self.checked('replayed-support', 'correction', alias='support')
        self.repair('awaiting_use', write=True)
        for i in range(learning_after_turn.MAX_ATTEMPTS_PER_WINDOW):
            self.db.execute("INSERT OR IGNORE INTO after_turn_attempts VALUES(?,?,?)",
                            (f'prior-{i}', learning_after_turn._stamp(None), 1))
        self.db.commit()
        calls = []
        with self.fixture.respond(calls, draft=False):
            self.scheduled()
        self.assertFalse(calls)
        self.assertFalse(self.fixture.pending())

    def test_early_and_mirrored_copies_do_not_launch_a_repeat(self):
        copies = [self.checked('copy-of-' + source, 'correction', value=source)
                  for source in ('owner', 'support')]
        self.fixture.mirror(copies)
        learning_after_turn.enqueue_observations(self.db, copies)
        self.db.commit()
        self.repair('awaiting_use', write=True)
        self.assertEqual(learning_batch._improve_groups(self.config, self.db, self.config['automation']), [])
        self.fixture.review(2)
        self.assertFalse(self.fixture.pending())

    def test_one_adverse_result_does_not_spend_as_ordinary_feedback(self):
        self.checked('one', 'correction')
        self.repair('recurring', write=True)
        calls = []
        with self.fixture.respond(calls, draft=False):
            self.scheduled()
        self.assertFalse(calls)

    def test_earlier_copy_cannot_lend_its_verdict_to_a_later_result(self):
        self.only_one_publication()
        self.checked('before', 'correction', value='same', offset=-30)
        self.checked('fresh', 'success', value='same', offset=30)
        self.assertEqual(self.repair('awaiting_use', write=True)['evidence'], [])
        self.checked('fresh-other')
        sample, = self.repair('observed')['evidence']
        self.assertEqual(sample['outcome'], 'success')

    def test_first_repair_does_not_count_a_control_that_ended_during_the_exchange(self):
        self.only_one_publication()
        intent, _ = self.published['publication_ms']
        self.db.execute("""UPDATE outcome_attempts SET started_at_ms=?,finished_at_ms=? WHERE answer_seq=(
            SELECT seq FROM messages WHERE session='control-before' AND role='assistant')""", (intent - 5, intent))
        self.db.commit()
        self.checked('replayed', value='control-before')
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])
        self.checked('genuinely-fresh')
        self.assertEqual(len(self.repair('observed')['evidence']), 1)

    def test_stale_read_after_confirmation_cannot_retract_a_fresh_repair_result(self):
        self.only_one_publication()
        _, end = self.published['publication_ms']
        self.db.execute("""UPDATE outcome_attempts SET started_at_ms=?,finished_at_ms=? WHERE answer_seq=(
            SELECT seq FROM messages WHERE session='control-before' AND role='assistant')""", (end + 40, end + 50))
        self.db.commit()
        self.checked('fresh', value='control-before', offset=30)
        self.assertEqual(len(self.repair('observed')['evidence']), 1)

    def test_first_publication_checks_earlier_aliases_only_within_the_same_client(self):
        self.only_one_publication()
        self.checked('before', 'correction', alias='copy', offset=-30)
        self.checked('renamed', alias='copy')
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])
        self.checked('other', 'correction', client='codex_desktop', alias='different', offset=-30)
        self.checked('fresh', alias='different')
        sample, = self.repair('observed')['evidence']
        self.assertEqual((sample['outcome'], sample['client']), ('success', 'codex_cli'))

    def test_undated_copy_cannot_be_used_to_confirm_a_follow_up(self):
        self.only_one_publication()
        self.checked('undated', 'correction', value='same', offset=None)
        self.checked('fresh', 'correction', value='same')
        self.checked('second-key', 'correction')
        self.assertEqual(len(self.repair('recurring')['evidence']), 1)
        self.assertEqual(self.rows()[self.version]['state'], 'monitoring')

    def only_one_publication(self):
        # A first repair may be the only staged candidate, e.g. after a manual install.
        original = learning.staged_candidates
        self.enterContext(patch.object(learning, 'staged_candidates', side_effect=lambda *a, **k: [
            row for row in original(*a, **k) if row['id'] == self.published['id']]))


class RepairInputTests(RepairHistoryFixture):
    def queue(self, value='pear', alias='sorted'):
        self.checked('a', 'correction', value=value, alias=alias)
        self.checked('b', 'correction', value='filtered')
        self.outcomes = self.fixture.review(2)['items'][0]['outcomes']
        job, = self.fixture.pending()
        self.before = self.rows()
        return job

    def assert_replay(self):
        after = self.rows()
        for version, before in self.before.items():
            for field in ('state', 'evidence_hash', 'revision', 'updated_at'):
                self.assertEqual(after[version][field], before[field])
        current = after[self.version]['evidence']
        self.assertEqual(len(current), 3)
        self.assertEqual({r['unit_id'] for r in current},
                         {r['unit_id'] for r in self.before[self.version]['evidence']})
        self.assertEqual(len({r['attempt_id'] for r in current}), 3)

    def test_normalized_copy_preserves_pending_repair_and_original_witness(self):
        job = self.queue()
        self.checked('renamed', 'correction', value='kiwi', alias='sorted')
        self.db.execute('PRAGMA reverse_unordered_selects=ON')
        self.assert_replay()
        self.db.execute('PRAGMA reverse_unordered_selects=OFF')
        self.fixture.review(3)
        self.assert_replay()
        pending, = self.fixture.pending()
        self.assertEqual((pending['id'], pending['witness']), (job['id'], job['witness']))

    def test_renamed_copy_after_skip_does_not_spend_a_second_attempt(self):
        job = self.queue(value='sorted', alias=None)
        used = learning_after_turn.status(self.db)['attempts_24h']
        calls = []
        with self.fixture.respond(calls, draft=False):
            self.fixture.run_item(job)
            self.checked('copy', 'correction', value='new-name', alias='sorted')
            self.fixture.review(3)
            for pending in self.fixture.pending():
                self.fixture.run_item(pending)
        self.assertEqual(len(calls), 1)
        self.assert_replay()
        self.assertEqual(learning_after_turn.status(self.db)['attempts_24h'] - used, 1)

    def test_added_normalization_of_a_known_literal_preserves_its_evidence(self):
        self.queue(alias=None)
        self.checked('copy', 'correction', value='pear', alias='sorted')
        self.assert_replay()
        after = self.fixture.review(3)['items'][0]['outcomes']
        self.assertEqual(after['signal_hash'], self.outcomes['signal_hash'])
        self.assertEqual(after['active']['loaded_turns'], 3)
        self.assertEqual(after['active']['measured_tasks'], 2)

    def test_previously_observed_literal_keeps_its_witness_after_normalization(self):
        self.checked('first', value='pear')
        before = self.repair('observed', write=True)
        self.checked('renamed', value='pear', alias='sorted')
        self.checked('copy', value='kiwi', alias='sorted')
        self.assertEqual(self.repair('observed'), before)

    def test_follow_up_label_can_belong_to_another_checked_copy(self):
        self.checked('first', value='a', alias='b')
        self.checked('second', value='b', alias='c')
        before = self.repair('observed', write=True)
        self.checked('third', value='c', alias='d')
        self.assertEqual(self.repair('observed'), before)

    def test_late_check_on_earlier_copy_keeps_the_verified_witness(self):
        self.checked('earlier', value='kiwi', alias='sorted')
        self.db.execute("UPDATE task_checks SET status='pending' WHERE session='earlier'")
        self.db.commit()
        self.checked('verified', value='pear', alias='sorted')
        before = self.repair('observed', write=True)
        self.db.execute("UPDATE task_checks SET status='verified' WHERE session='earlier'")
        self.db.commit()
        self.assertEqual(self.repair('observed'), before)

    def test_input_labels_are_stable_across_order_and_scoped_to_the_family(self):
        from scripts.learning_outcomes import input_representatives

        checks = [('one', 'a', 'b'), ('one', 'b', 'c'), ('one', 'd', 'c'), ('two', 'd', 'x')]
        for order in (checks, reversed(checks)):
            representative = input_representatives(order)
            self.assertEqual({representative(('one', k)) for k in 'abcd'}, {('one', 'c')})
            self.assertEqual(representative(('two', 'd')), ('two', 'x'))

    def test_late_bridge_retracts_independent_support_and_job(self):
        self.queue()
        self.checked('bridge', 'correction', value='filtered', alias='sorted')
        self.fixture.review(3)
        item = self.rows()[self.version]
        self.assertEqual(item['state'], 'monitoring')
        self.assertEqual(len({f['unit_id'] for f in item['evidence']}), 1)
        self.assertFalse(self.fixture.pending())

    def test_distinct_evidence_and_changed_verdict_revise_the_problem(self):
        self.queue()
        self.checked('different', 'correction', value='new-case')
        fresh = self.rows(write=True)[self.version]
        self.assertNotEqual(fresh['evidence_hash'], self.before[self.version]['evidence_hash'])
        self.checked('copy', 'success', value='kiwi', alias='sorted')
        revised = self.rows()[self.version]
        self.assertNotEqual(revised['evidence_hash'], fresh['evidence_hash'])
        self.assertEqual({f['unit_id'] for f in revised['evidence']}, {f['unit_id'] for f in fresh['evidence']})
        self.assertEqual(revised['state'], 'confirmed')


class ReportRepairTests(RepairHistoryFixture):
    publication_options = {'instruction': 'Always also include the number of input rows in the report.'}

    def report(self, answer):
        from scripts.learning_task_receipts import report_evidence

        self.checked('later')
        self.db.execute("UPDATE observed_turns SET answer=? WHERE session='later'", (answer,))
        self.db.execute("UPDATE messages SET excerpt=? WHERE session='later' AND role='assistant'", (answer,))
        receipt = json.loads(self.db.execute("SELECT receipt FROM task_checks WHERE session='later'").fetchone()[0])
        receipt['result']['output'] = 'f' * 64
        report_evidence(self.db, ('codex', 'later', 'first'), receipt, counts={'input rows': 3, 'output rows': 3})
        self.db.execute("UPDATE task_checks SET receipt=? WHERE session='later'", (json.dumps(receipt),))
        self.db.commit()

    def test_equal_number_for_a_different_measure_cannot_verify_a_repair(self):
        self.report('Output rows: 3')
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])

    def test_valid_count_on_a_replaced_check_cannot_prove_the_previous_requirement(self):
        self.db.execute("UPDATE task_checks SET receipt=json_set(receipt,'$.result.checks[0]','other file') "
                        "WHERE session IN ('owner','support')")
        self.db.commit()
        self.report('Input rows: 3')
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])

    def test_lost_lesson_rule_cannot_turn_a_file_only_check_into_a_repair(self):
        self.checked('later')
        self.repair('awaiting_use', write=True)
        self.db.execute("UPDATE learning_lessons SET lesson=json_remove(lesson,'$.rule')")
        self.assertEqual(self.repair('awaiting_use', write=True)['evidence'], [])
        self.db.execute("UPDATE learning_lessons SET lesson=json_set(lesson,'$.rule','Use new formatting.')")
        self.assertEqual(self.repair('awaiting_use', write=True)['evidence'], [])

    def test_recheck_reply_and_publication_without_reusing_an_old_success(self):
        self.report('Input rows: 3')
        result = self.repair('observed', write=True)
        self.assertEqual(result['incremental_benefit'], 'not_established')
        self.assertNotIn('Input rows', json.dumps(result))
        candidate = json.loads(self.candidate.read_text())
        write_json(self.candidate, dict(candidate, basic_checks={}))
        self.assertEqual(self.repair('awaiting_use', write=True)['evidence'], [])
        write_json(self.candidate, candidate)
        self.repair('observed', write=True)
        self.db.execute("UPDATE observed_turns SET answer='Input rows: 4' WHERE session='later'")
        self.db.execute("UPDATE messages SET excerpt='Input rows: 4' WHERE session='later' AND role='assistant'")
        self.assertEqual(self.repair('awaiting_use', write=True)['evidence'], [])


class RepairHistoryTests(RepairHistoryFixture):
    def test_retrying_a_command_does_not_check_the_users_separate_correction(self):
        self.checked('new')
        pair = ('codex', 'owner', 'review')
        learning.observe(self.fixture.project, *pair, 'user', 'Fix the missing invoice in the answer.', [],
                         target_turn='first', defer_feedback=True)
        learning.observe(self.fixture.project, *pair, 'assistant', 'I received the correction.', [],
                         capture_facts={'journal': {'client': 'codex_cli', 'reads': {}}})
        self.assertTrue(self.db.execute("SELECT 1 FROM outcome_events WHERE origin='feedback'").fetchone())
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])

    def test_weaker_check_in_the_same_family_cannot_verify_the_repair(self):
        self.checked('new')
        self.repair('observed')
        self.db.execute("UPDATE task_checks SET receipt=json_set(receipt,'$.result.checks[0]','exists') "
                        "WHERE session='new'")
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])

    def test_a_passing_file_check_that_missed_the_correction_still_needs_proof(self):
        from scripts import learning_problem_report

        self.checked('new')
        self.repair('observed', write=True)
        self.db.execute("UPDATE task_checks SET receipt=json_remove(receipt,'$.corrected') WHERE session='owner'")
        pending = self.repair('awaiting_use', write=True)
        self.assertEqual(pending['evidence'], [])
        history = learning_problems.status(self.db, self.config)
        summary = learning_problem_report.summary(self.db, self.config, history)
        self.assertIn('repair_result_unverified', [w['reason'] for w in summary['waiting']])
        self.assertIn('did not verify the repaired requirement', learning_problem_report.html(summary))
        self.assertFalse(self.fixture.pending())
        self.db.commit()
        self.checked('later', 'correction')
        outcome, = self.repair('recurring', write=True)['evidence']
        self.assertEqual(outcome['outcome'], 'correction')

    def test_receipt_without_use_remains_pending_and_read_only(self):
        before = self.db.total_changes
        repair = self.repair('awaiting_use')
        self.assertEqual(repair['evidence'], [])
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(self.repair('awaiting_use', write=True), repair)
        before = self.db.total_changes
        self.assertEqual(self.repair('awaiting_use', write=True), repair)
        self.assertEqual(self.db.total_changes, before)

    def test_matched_later_success_is_an_observation_only(self):
        self.checked('novel-control')
        repair = self.repair('observed', write=True)
        sample, = repair['evidence']
        self.assertEqual(sample['client'], 'codex_cli')
        self.assertEqual(sample['outcome'], 'success')
        self.assertEqual(repair['incremental_benefit'], 'not_established')
        self.assertFalse(self.fixture.pending())
        raw = json.dumps(repair)
        for text in ('novel-control', 'invoice-check', str(self.fixture.project), 'Always include'):
            self.assertNotIn(text, raw)
        self.assertEqual(self.repair('observed'), repair)

    def test_receipt_replayed_in_another_session_is_not_independent(self):
        self.checked('new-session', value='owner')
        self.checked('also-copied', value='different', alias='support')
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])

    def test_other_client_and_other_family_do_not_prove_a_repair(self):
        self.checked('unrelated', family='totals')
        self.checked('desktop', client='codex_desktop')
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])

    def test_missing_and_overlapping_times_do_not_count(self):
        self.checked('unknown-time', offset=None)
        self.checked('overlap', offset=0)
        self.checked('old-input', offset=-1000)
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])

    def test_unchecked_load_does_not_confirm_reuse(self):
        self.original('unmeasured')
        self.db.execute("DELETE FROM observations WHERE session='unmeasured'")
        self.db.commit()
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])

    def test_follow_up_turn_without_a_new_read_marks_the_checked_first_result(self):
        self.checked('later')
        self.repair('observed', write=True)
        pair = ('codex', 'later', 'revision')
        self.assertTrue(learning.observe(self.fixture.project, *pair, 'user', 'Fix the incorrect row in the output.',
                                         [], target_turn='first', defer_feedback=True))
        self.assertTrue(learning.observe(self.fixture.project, *pair, 'assistant', 'I received the correction.', [],
                                         capture_facts={'journal': {'client': 'codex_cli', 'reads': {}}}))
        event = self.db.execute("""SELECT attempt FROM outcome_events WHERE kind='verdict'
                                  AND origin='feedback' AND status='correction'""").fetchone()
        self.assertIsNotNone(event)
        sample, = self.repair('recurring', write=True)['evidence']
        self.assertEqual((sample['attempt_id'], sample['outcome']), (event[0], 'correction'))
        self.assertEqual(self.rows()[self.version]['state'], 'monitoring')

    def test_late_feedback_reopens_observation_without_authorizing_rollback(self):
        self.checked('later')
        self.repair('observed', write=True)
        write_observation(self.db, 'codex', 'later', 'first', 'after', 'correction', 'invoice', 'late',
                          bindings={'ledger': self.version}, excerpt='A later correction.',
                          details={'review_turn': 'second'})
        self.db.commit()
        result = self.repair('recurring', write=True)
        self.assertEqual(result['evidence'][0]['outcome'], 'correction')
        self.assertEqual(self.rows()[self.version]['state'], 'monitoring')
        self.assertEqual(tree_hash(self.fixture.skill), self.version)
        self.db.execute("DELETE FROM observations WHERE session='later' AND kind='correction'")
        self.db.commit()
        self.repair('observed', write=True)

    def test_two_fresh_defects_link_the_next_version_to_its_parent(self):
        self.checked('next-1', 'correction')
        self.checked('next-2', 'correction')
        self.repair('recurring', write=True)
        current = self.rows()[self.version]
        self.assertEqual(current['state'], 'confirmed', current)
        self.assertEqual(current['recurrence']['problem_id'], self.known['problem_id'])
        self.assertEqual(current['recurrence']['publication_id'], self.event['event_id'])
        self.assertNotEqual(current['problem_id'], self.known['problem_id'])
        self.fixture.review(2)
        self.fixture.review(3)
        self.assertEqual(len(self.fixture.pending()), 1)
        self.assertEqual(self.rows()[self.version]['improve']['queue_id'], self.fixture.pending()[0]['id'])

    def test_duplicate_input_and_one_new_failure_cannot_create_a_second_confirmation(self):
        self.checked('training-copy', 'correction', value='owner')
        self.checked('new-input', 'correction')
        self.checked('replay', 'correction', value='new-input')
        result = self.repair('recurring', write=True)
        self.assertEqual(len(result['evidence']), 1)
        self.assertEqual(self.rows()[self.version]['state'], 'monitoring')

    def test_withdrawing_observations_removes_a_success_and_its_references(self):
        self.checked('removed')
        observed = self.repair('observed', write=True)
        sample, = observed['evidence']
        self.db.execute("DELETE FROM observations WHERE session='removed'")
        self.db.execute("DELETE FROM task_checks WHERE session='removed'")
        self.db.commit()
        self.assertEqual(self.repair('awaiting_use', write=True)['evidence'], [])
        self.assertNotIn(sample['attempt_id'], json.dumps(self.rows()))

    def test_changed_tree_does_not_inherit_the_repair(self):
        self.repair('awaiting_use', write=True)
        self.fixture.manifest.write_text(self.fixture.manifest.read_text() + 'Manual edit.\n')
        self.checked('on-owner-tree')
        self.assertEqual(self.repair('superseded', write=True)['evidence'], [])

    def test_invalid_catalog_receipt_cannot_attest_to_the_new_version(self):
        self.checked('ok')
        self.repair('observed')
        record = json.loads(self.candidate.read_text())
        record['catalog']['target_hash'] = '8' * 64
        write_json(self.candidate, record)
        self.assertNotIn('repair', self.rows()[self.known['version']])

    def test_wrong_job_receipt_cannot_attribute_the_repair(self):
        self.repair('awaiting_use')
        record = json.loads(self.candidate.read_text())
        record['lesson']['problem']['queue_id'] += 1
        write_json(self.candidate, record)
        self.assertNotIn('repair', self.rows()[self.known['version']])

    def test_periodic_report_surfaces_observation_without_an_extra_request(self):
        self.checked('healthy')
        report = self.fixture.review(2)
        self.assertIn('repairs', report)
        item, = report['repairs']
        self.assertEqual(item['problem_id'], self.known['problem_id'])
        self.assertEqual(item['status'], 'observed')
        self.assertIn('observed', Path(report['report_html']).read_text())
        self.assertFalse(self.fixture.pending())

    def test_pinned_recurrence_retains_history_without_repairing(self):
        from scripts import learning_curator

        self.checked('later-first', 'correction')
        self.checked('later-second', 'correction')
        with patch.object(learning_curator, 'pinned_source', return_value=True):
            self.repair('recurring')
            self.fixture.review(2)
            self.assertFalse(self.fixture.pending())
            self.assertEqual(self.rows()[self.version]['improve']['reason'], 'pinned')

    def test_scheduled_repeat_uses_one_slot_even_on_redelivery(self):
        self.checked('new-one', 'correction')
        self.checked('new-two', 'correction')
        self.repair('recurring', write=True)
        before = learning_after_turn.status(self.db)['attempts_24h']
        calls = []
        with self.fixture.respond(calls, draft=False):
            self.scheduled()
            self.scheduled()
            self.fixture.review(2)
        self.assertEqual(len(calls), 1)
        self.assertIn('repair', calls[0])
        self.assertEqual(learning_after_turn.status(self.db)['attempts_24h'], before + 1)
        self.assertFalse(self.fixture.pending())

    def test_early_repeat_does_not_double_charge(self):
        self.checked('new-one', 'correction')
        self.checked('new-two', 'correction')
        self.repair('recurring')
        self.fixture.review(2)
        queued, = self.fixture.pending()
        before = learning_after_turn.status(self.db)['attempts_24h']
        calls = []
        with self.fixture.respond(calls, draft=False):
            self.fixture.run_item(queued)
            self.scheduled()
        self.assertEqual(len(calls), 1)
        self.assertEqual(learning_after_turn.status(self.db)['attempts_24h'], before + 1)

    def test_repeat_is_cancelled_if_the_new_basis_is_withdrawn(self):
        self.checked('new-one', 'correction')
        self.checked('new-two', 'correction')
        self.repair('recurring')
        self.fixture.review(2)
        queued, = self.fixture.pending()
        self.db.execute("DELETE FROM observations WHERE session='new-two'")
        self.db.execute("DELETE FROM task_checks WHERE session='new-two'")
        self.db.commit()
        calls = []
        with self.fixture.respond(calls):
            self.fixture.run_item(queued)
        self.assertFalse(calls)
        self.assertEqual(self.rows()[self.version]['state'], 'monitoring')
        self.assertFalse(self.fixture.pending())

    def test_prior_comparison_input_and_training_alias_remain_excluded(self):
        self.checked('old-pass', value='prior')
        self.checked('literal', value='bridge', alias='support')
        self.checked('duplicate-alias', value='other', alias='bridge')
        self.assertEqual(self.repair('awaiting_use')['evidence'], [])

    def test_overlapping_training_artifacts_do_not_spend_an_exhausted_repeat(self):
        rows = [self.checked(session, 'correction') for session in ('new-one', 'new-two')]
        self.fixture.mirror(rows)
        self.repair('recurring', write=True)
        for i in range(learning_after_turn.MAX_ATTEMPTS_PER_WINDOW):
            self.db.execute("INSERT OR IGNORE INTO after_turn_attempts VALUES(?,?,?)",
                            (f'prior-{i}', learning_after_turn._stamp(None), 1))
        self.db.commit()
        self.assertEqual(learning_batch._improve_groups(self.config, self.db, self.config['automation']), [])
        learning.record(self.db, 'outside', 'ledger', self.version, 'session', 'codex',
                        'other', 'first', 'unrelated', None, 'correction', 'Compare both currencies.', True)
        groups = learning_batch._improve_groups(self.config, self.db, self.config['automation'])
        self.assertEqual([r['witness'] for r in groups[0]['rows']], ['outside'])
        self.db.execute("UPDATE evidence SET consumed=1 WHERE witness='outside'")
        self.scheduled()
        self.assertEqual(self.rows()[self.version]['improve']['reason'], 'attempt_budget')
        self.db.execute("DELETE FROM after_turn_attempts WHERE witness LIKE 'prior-%'")
        self.db.commit()
        calls = []
        with self.fixture.respond(calls, draft=False):
            self.scheduled()
        self.assertEqual(len(calls), 1)

    def test_catalog_absent_and_validated_snapshot_is_not_verified_publication(self):
        self.repair('awaiting_use')
        record = json.loads(self.candidate.read_text())
        record.update(status='applied_verified',
                      catalog={'verified': False, 'reason': 'native_catalog_probe_unavailable'})
        write_json(self.candidate, record)
        self.assertNotIn('repair', self.rows()[self.known['version']])

    def test_owner_restore_of_identical_content_cannot_resurrect_a_verified_use(self):
        self.checked('confirmed-use')
        self.repair('observed', write=True)
        old = self.fixture.manifest.read_text()
        self.fixture.manifest.write_text(old + 'Intervening manual change.\n')
        self.repair('superseded', write=True)
        self.fixture.manifest.write_text(old)
        self.repair('superseded')

    def test_second_publication_preserves_the_chain_but_needs_its_own_new_use(self):
        from tests.test_learning_basic import BasicPublicationTests

        self.checked('second-author', 'correction')
        self.checked('second-support', 'correction', teach=False)
        self.db.execute("UPDATE observations SET excerpt=? WHERE session='second-author'",
                        ('Always also include a currency code with each invoice.',))
        self.db.commit()
        self.repair('recurring', write=True)
        self.fixture.review(2)
        job, = self.fixture.pending()
        with (self.fixture.respond([]),
              patch('scripts.learning_candidates.native_catalog_probe', return_value=BasicPublicationTests.native_probe),
              patch('scripts.learning_candidates.verify_candidate', side_effect=AssertionError('A/B not approved'))):
            report = self.fixture.run_item(job)
        self.assertEqual(report['items'][0]['result']['candidate']['status'], 'applied_checked')
        self.assertIn('currency code', self.fixture.manifest.read_text())
        latest = self.rows(write=True)
        self.assertEqual(latest[self.version]['repair']['status'], 'awaiting_use')
        self.assertEqual(latest[self.version]['recurrence']['problem_id'], self.known['problem_id'])
        self.assertEqual(latest[self.known['version']]['repair']['status'], 'superseded')
        self.checked('first-generation-copy', value='owner')
        self.assertEqual(self.rows()[self.version]['repair']['status'], 'awaiting_use')
        self.checked('second-exercise')
        self.assertEqual(self.rows()[self.version]['repair']['status'], 'observed')

    def test_periodic_repeat_releases_preflight_and_uses_one_real_reservation(self):
        from scripts import learning_repairs

        self.checked('first-later', 'correction')
        self.checked('second-later', 'correction')
        self.repair('recurring')
        current = self.rows(write=True)[self.version]
        entry = {'problem': learning_repairs.reference(current), 'review_id': 2}
        before = learning_after_turn.status(self.db)['attempts_24h']

        def send(status):
            def run():
                self.assertEqual(learning_after_turn.status(self.db)['attempts_24h'], before + 1)
                return {'status': status}

            return learning_repairs.optimizer_attempt(self.config, self.db, entry, self.fixture.state / 'mock', run)

        send('preflight_error')
        self.assertEqual(learning_after_turn.status(self.db)['attempts_24h'], before)
        send('completed')
        with self.assertRaisesRegex(ValueError, 'already'):
            send('completed')
        self.assertEqual(learning_after_turn.status(self.db)['attempts_24h'], before + 1)

    def test_exhausted_repeat_budget_does_not_fall_through_to_scheduled_work(self):
        self.checked('new-one', 'correction')
        self.checked('new-two', 'correction')
        self.repair('recurring', write=True)
        for i in range(learning_after_turn.MAX_ATTEMPTS_PER_WINDOW):
            self.db.execute("INSERT OR IGNORE INTO after_turn_attempts VALUES(?,?,?)",
                            (f'prior-{i}', learning_after_turn._stamp(None), 1))
        self.db.execute("UPDATE learning_automation_schedule SET last_started_at='2000-01-01T00:00:00Z'")
        self.db.commit()
        learning_batch.run_batch(self.config, self.db, update=self.fail)
        self.assertEqual(self.rows()[self.version]['improve']['reason'], 'attempt_budget')
        self.assertEqual(tree_hash(self.fixture.skill), self.version)
