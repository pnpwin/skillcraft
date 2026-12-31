"""Resume the exact periodic rollback across the filesystem and journal commits."""
import shutil
import unittest
from unittest.mock import patch

from scripts import learning, learning_candidates as candidates, learning_curator, learning_periodic as periodic
from scripts import learning_promotion as promotion
from scripts.learning_revision_review import review_revision, verify_receipt
from scripts.utils import read_json, tree_hash, write_json
from tests import test_learning_candidates, test_learning_periodic
from tests.revision_review_fixtures import approve


class PeriodicRollbackTests(unittest.TestCase):
    def setUp(self):
        self.fx = fx = test_learning_periodic.PeriodicReviewTest()
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        self.live = fx.skill(fx.live, 'Use the word correct.')
        self.before = tree_hash(self.live)
        fx.policy['defaults']['repeats'] = 2
        fx.policy['automation']['continuous_learning'] = {'rollback_on_regression': True}
        holdout = fx.project / 'holdout.json'
        data = read_json(holdout)
        data['evals'][0]['protect'] = True
        write_json(holdout, data)
        fx.enroll()
        self.config = learning.config_for(fx.project)
        self.state = self.config['state']
        self.folder = self.state / 'periodic-reviews' / '1'
        self.report = self.folder / 'report.json'
        self.record = self.publish()
        self.path = self.state / 'candidates' / self.record['id'] / 'candidate.json'
        self.event = self.record['publication']['event_id']
        self.rollback = self.enterContext(patch.object(candidates, 'rollback_candidate',
                                                       wraps=candidates.rollback_candidate))
        self.exchange = self.enterContext(patch.object(promotion, '_atomic_exchange', wraps=promotion._atomic_exchange))

    def publish(self):
        proof = test_learning_candidates.LearningCandidates()
        staged = candidates.stage_candidate(
            content_path=self.fx.skill(self.fx.home / 'proposal', 'Use a different literal.'),
            state_dir=self.state, project_root=self.fx.project, name=self.live.name, kind='revision',
            source_path=self.live)
        options = dict(candidate_id=staged['id'], state_dir=self.state)

        def quality(skill, _evals, workspace, _model, **kwargs):
            return proof.quality_report(skill, workspace, previous=kwargs['previous'])

        def review(source, snapshot, record, receipt):
            binding = dict(source_hash=record['source_hash'], candidate_hash=record['candidate_hash'],
                           policy_hash=self.config['fingerprint'])
            if receipt is None:
                return review_revision(source, snapshot, reviewer=approve, **binding)
            verify_receipt(receipt, source, snapshot, **binding)
            return receipt

        def probe(path, *, harness):
            return {'harness': harness, 'path': str(path), 'hash': tree_hash(path)}

        checked = candidates.verify_candidate(**options, model='test', evals=self.fx.home / 'evals.json',
                                              workspace=self.fx.home / 'verify', run_quality=quality,
                                              render_review=proof.render_review)
        self.assertTrue(checked['trusted_pass'])
        applied = candidates.apply_candidate(**options, project_root=self.fx.project, harness='codex',
                                             catalog_probe=probe, revision_review=review, origin='scheduled')
        self.assertEqual('applied_verified', applied['status'])
        return applied

    def stop_after_restore(self):
        def stop(**kwargs):
            self.rollback(**kwargs)
            raise KeyboardInterrupt

        with patch.object(candidates, 'rollback_candidate', side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.fx.review(1)
        self.assertEqual('audited', read_json(self.report)['items'][0]['status'])
        self.assertEqual('rolled_back', read_json(self.path)['status'])
        self.assertEqual(self.before, tree_hash(self.live))
        self.assertEqual([], self.seen())

    def seen(self):
        with learning.connection(self.config) as db:
            return [tuple(row) for row in db.execute(
                'SELECT event_id,completed,regressed,considered_improvement,audit_start_event_id '
                'FROM learning_periodic_seen')]

    def finish(self):
        original = read_json(self.report)['items'][0]
        record = read_json(self.path)
        identity = promotion.directory_identity(self.live)
        for _ in range(2):
            item, = self.fx.review(1)['items']
            self.assertEqual('rolled_back', item['status'], item.get('reason'))
            self.assertTrue(item['finished'])
            self.assertEqual(item['regression_action'], 'rolled_back')
            self.assertEqual(item['audit'], original['audit'])
            self.assertEqual(item['regressions'], original['regressions'])
            self.assertEqual(item['restored_hash'], self.before)
            self.assertEqual([item], read_json(self.report)['items'])
            self.assertIn('rolled_back', (self.folder / 'report.html').read_text())
            self.assertEqual([(self.event, 1, 1, 1, self.event)], self.seen())
            self.assertEqual(record, read_json(self.path))
            self.assertEqual(identity, promotion.directory_identity(self.live))
            self.assertEqual(self.before, tree_hash(self.live))
        self.assertEqual((1, 1), (self.rollback.call_count, self.exchange.call_count))
        self.assertEqual(1, len(self.fx.quality_calls))
        self.assertEqual([], self.fx.optimizer_calls)
        self.assertEqual([], self.fx.review_evidence)

    def test_returned_rollback_before_the_report(self):
        self.stop_after_restore()
        self.finish()

    def test_report_write_did_not_commit(self):
        def stop(path, report):
            if path == self.report and report['items'][0]['status'] == 'rolled_back':
                raise KeyboardInterrupt
            write_json(path, report)

        with patch.object(periodic, 'write_json', stop), self.assertRaises(KeyboardInterrupt):
            self.fx.review(1)
        self.assertEqual('audited', read_json(self.report)['items'][0]['status'])
        self.finish()

    def stop_after_report(self):
        with (patch.object(periodic, '_record_target', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.fx.review(1)
        self.assertEqual('rolled_back', read_json(self.report)['items'][0]['status'])
        self.assertEqual([], self.seen())

    def test_report_saved_before_journal_write(self):
        self.stop_after_report()
        self.finish()

    def test_saved_rollback_requires_the_same_audit(self):
        self.stop_after_report()
        report = read_json(self.report)
        report['items'][0]['regressions'][0]['active_passes'] = 1
        write_json(self.report, report)
        self.assert_uncredited()

    def test_saved_rollback_requires_the_same_publication(self):
        self.assert_saved_publication_rejected('event_id', 'another:' + self.record['candidate_hash'])

    def test_saved_rollback_requires_the_same_publication_origin(self):
        self.assert_saved_publication_rejected('origin', 'manual')

    def test_saved_rollback_requires_the_same_publication_predecessor(self):
        self.assert_saved_publication_rejected('before_hash', '0' * 64)

    def test_saved_rollback_requires_the_same_publication_revision(self):
        self.assert_saved_publication_rejected('after_hash', '0' * 64)

    def assert_saved_publication_rejected(self, key, value):
        self.stop_after_report()
        record = read_json(self.path)
        record['publication'][key] = value
        write_json(self.path, record)
        self.assert_uncredited()

    def test_saved_rollback_requires_the_receipt(self):
        self.stop_after_report()
        record = read_json(self.path)
        record['rollback'].pop('periodic_audit', None)
        write_json(self.path, record)
        self.assert_uncredited()

    def test_a_saved_report_cannot_credit_a_manual_restore(self):
        with (patch.object(candidates, 'rollback_candidate', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.fx.review(1)
        self.rollback(candidate_id=self.record['id'], state_dir=self.state)
        report = read_json(self.report)
        report['items'][0].update(status='rolled_back', regression_action='rolled_back', restored_hash=self.before)
        write_json(self.report, report)
        self.assert_uncredited()

    def legacy_report(self):
        self.stop_after_report()
        cohort = self.folder / 'cohort.json'
        data = read_json(cohort)
        data['plans'][0].pop('rollback_receipts', None)
        write_json(cohort, data)
        record = read_json(self.path)
        record['rollback'].pop('periodic_audit', None)
        write_json(self.path, record)
        report = read_json(self.report)
        del report['items'][0]['review_id']
        write_json(self.report, report)
        return report

    def test_legacy_saved_result_can_still_finish(self):
        self.legacy_report()
        self.finish()

    def test_legacy_recommendation_is_not_a_completed_rollback(self):
        report = self.legacy_report()
        report['items'][0]['regression_action'] = 'rollback_recommended'
        write_json(self.report, report)
        self.assert_uncredited()

    def test_legacy_report_cannot_claim_a_manual_publication(self):
        self.legacy_report()
        cohort = self.folder / 'cohort.json'
        data = read_json(cohort)
        for event in ('latest', 'start'):
            data['plans'][0][event]['origin'] = 'manual'
        write_json(cohort, data)
        self.assert_uncredited()

    def test_legacy_rollback_without_a_regression_is_not_credited(self):
        report = self.legacy_report()
        report['items'][0]['regressions'] = []
        write_json(self.report, report)
        self.assert_uncredited()

    def test_legacy_result_from_another_review_is_not_credited(self):
        report = self.legacy_report()
        report['review_id'] = 7
        write_json(self.report, report)
        self.assert_uncredited()

    def test_legacy_header_cannot_override_a_conflicting_item(self):
        report = self.legacy_report()
        report['items'][0]['review_id'] = 7
        write_json(self.report, report)
        self.assert_uncredited()

    def test_current_report_header_must_match_the_review(self):
        self.stop_after_report()
        report = read_json(self.report)
        report['review_id'] = 7
        write_json(self.report, report)
        self.assert_uncredited()

    def test_current_report_still_requires_the_review_id_on_the_item(self):
        self.stop_after_report()
        report = read_json(self.report)
        del report['items'][0]['review_id']
        write_json(self.report, report)
        self.assert_uncredited()

    def test_write_error_keeps_the_saved_audit_available(self):
        def stop(path, report):
            if path == self.report and report['items'][0]['status'] == 'rolled_back':
                raise OSError('Temporary write error')
            write_json(path, report)

        with patch.object(periodic, 'write_json', stop), self.assertRaises(OSError):
            self.fx.review(1)
        self.assertEqual('audited', read_json(self.report)['items'][0]['status'])
        self.assertEqual([], self.seen())
        self.finish()

    def test_recovered_report_is_saved_before_the_journal(self):
        self.stop_after_restore()
        self.stop_after_report()
        self.finish()

    def test_unrelated_later_visit_does_not_replace_the_missing_journal_entry(self):
        self.stop_after_restore()
        with learning.connection(self.config) as db:
            periodic._record_target(db, str(self.live), 'visit', 2)
            db.commit()
        self.finish()
        with learning.connection(self.config) as db:
            self.assertEqual(2, db.execute(
                "SELECT review_id FROM learning_periodic_targets WHERE kind='visit'").fetchone()[0])

    def test_journal_commit_before_finished_flag_does_not_repeat_the_write(self):
        with learning.connection(self.config) as db:
            periodic._ensure_review_state(db)
            db.executescript('''
                CREATE TABLE visits (kind TEXT);
                CREATE TRIGGER count_seen AFTER INSERT ON learning_periodic_seen
                    BEGIN INSERT INTO visits VALUES ('seen'); END;
                CREATE TRIGGER count_update AFTER UPDATE ON learning_periodic_seen
                    BEGIN INSERT INTO visits VALUES ('updated'); END;
                CREATE TRIGGER count_revisit AFTER UPDATE ON learning_periodic_targets
                    BEGIN INSERT INTO visits VALUES ('revisit'); END;
            ''')
        save = periodic._write_report

        def stop(folder, report):
            if report['items'][0].get('finished'):
                raise KeyboardInterrupt
            save(folder, report)

        with patch.object(periodic, '_write_report', stop), self.assertRaises(KeyboardInterrupt):
            self.fx.review(1)
        self.assertEqual([(self.event, 1, 1, 1, self.event)], self.seen())
        self.finish()
        with learning.connection(self.config) as db:
            self.assertEqual(['seen'], [row[0] for row in db.execute('SELECT kind FROM visits')])

    def test_changed_approval_only_finishes_the_historical_rollback(self):
        self.stop_after_restore()
        data = read_json(self.fx.project / 'train.json')
        data['evals'][0]['prompt'] = 'Use an independently approved new fixture.'
        write_json(self.fx.project / 'train.json', data)
        self.fx.enroll()
        self.finish()
        self.assertEqual('stale_inputs', read_json(self.report)['status'])

    def test_no_opencode_runner_is_needed_for_bookkeeping(self):
        from scripts import learning_dispatch

        self.fx.policy['automation']['harnesses'] = {'opencode': {'model': 'fixture/offline'}}
        self.fx.enroll()
        self.config = learning.config_for(self.fx.project)
        self.stop_after_restore()
        with (learning.connection(self.config) as db, learning_dispatch.automatic(self.config, db, background=True),
              patch('scripts.scheduler_opencode.snapshot_command', side_effect=RuntimeError) as runner):
            self.finish()
            runner.assert_not_called()

    def assert_uncredited(self):
        before = (tree_hash(self.live), promotion.tree_modes(self.live), promotion.directory_identity(self.live))
        record = read_json(self.path)
        calls = self.rollback.call_count, self.exchange.call_count, len(self.fx.quality_calls)
        for _ in range(2):
            item, = self.fx.review(1)['items']
            self.assertNotEqual('rolled_back', item['status'])
            self.assertEqual([], self.seen())
            self.assertEqual(record, read_json(self.path))
            self.assertEqual(before, (tree_hash(self.live), promotion.tree_modes(self.live),
                                      promotion.directory_identity(self.live)))
        self.assertEqual(calls, (self.rollback.call_count, self.exchange.call_count, len(self.fx.quality_calls)))
        self.assertEqual([], self.fx.optimizer_calls)

    def test_manual_rollback_of_same_version_after_the_audit(self):
        with (patch.object(candidates, 'rollback_candidate', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.fx.review(1)
        self.rollback(candidate_id=self.record['id'], state_dir=self.state)
        self.assertEqual(tree_hash(self.live), self.before)
        self.assert_uncredited()

    def test_other_review_cannot_claim_the_same_rollback(self):
        self.stop_after_restore()
        shutil.copytree(self.folder, self.folder.with_name('2'))
        item, = self.fx.review(2)['items']
        self.assertNotEqual(item['status'], 'rolled_back')
        self.assertEqual([], self.seen())
        self.finish()

    def test_legacy_candidate_without_an_automatic_receipt_is_not_credited(self):
        self.stop_after_restore()
        record = read_json(self.path)
        record['rollback'].pop('periodic_audit', None)
        write_json(self.path, record)
        self.assert_uncredited()
        self.assertIn('No receipt', read_json(self.report)['items'][0]['reason'])

    def test_different_publication_is_not_credited(self):
        self.stop_after_restore()
        record = read_json(self.path)
        record['publication']['event_id'] = 'another:' + record['candidate_hash']
        write_json(self.path, record)
        self.assert_uncredited()

    def test_altered_audit_is_not_credited(self):
        self.stop_after_restore()
        report = read_json(self.report)
        report['items'][0]['regressions'][0]['active_passes'] = 1
        write_json(self.report, report)
        self.assert_uncredited()

    def test_altered_cohort_is_not_credited(self):
        self.stop_after_restore()
        cohort = self.folder / 'cohort.json'
        data = read_json(cohort)
        data['plans'][0]['evidence_hash'] = 'different'
        write_json(cohort, data)
        self.assert_uncredited()

    def test_owner_edit_after_rollback_is_preserved(self):
        self.stop_after_restore()
        self.fx.skill(self.live, 'Owner update.')
        self.assert_uncredited()

    def test_owner_permission_change_after_rollback_is_preserved(self):
        self.stop_after_restore()
        skill = self.live / 'SKILL.md'
        skill.chmod(skill.stat().st_mode ^ 0o100)
        self.assert_uncredited()

    def test_owner_replacement_after_rollback_is_preserved(self):
        self.stop_after_restore()
        original = self.live.rename(self.fx.home / 'original')
        shutil.copytree(original, self.live)
        self.assert_uncredited()

    def test_owner_pin_after_rollback_is_preserved(self):
        self.stop_after_restore()
        learning_curator.pin(root=self.fx.project, skill=self.live.name,
                             source=self.live.relative_to(self.fx.project).as_posix())
        self.assert_uncredited()

    def test_new_publication_is_preserved(self):
        self.stop_after_restore()
        self.fx.publish('Owner decided on a newer version.')
        self.assert_uncredited()
