"""Only finish a description exchange that already took place in this review."""
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import learning, learning_candidates as candidates, learning_curator, learning_promotion as promotion
from scripts.utils import read_json, tree_hash, write_json
from tests import test_learning_description as fixtures


class DescriptionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.selection = s = fixtures.SelectionTests()
        self.addCleanup(s.doCleanups)
        s.setUp()
        s.approved_cases()
        self.fx, self.live = s.fx, s.live
        self.config = learning.config_for(self.fx.project)
        self.state = self.config['state']
        self.verify = candidates.verify_catalog
        self.probe = self.enterContext(patch.object(candidates, 'verify_catalog', wraps=self.verify))
        self.exchange = self.enterContext(patch.object(promotion, '_atomic_exchange', wraps=promotion._atomic_exchange))

    def calls(self):
        s = self.selection
        return s.optimizer.call_count, s.runner.call_count, s.quality_model.call_count, len(self.fx.review_evidence)

    def holdout(self):
        with learning.connection(self.config) as db:
            return [tuple(row) for row in db.execute('SELECT * FROM protected_session_cases')]

    def interrupt(self, stage='before_probe'):
        save = candidates._save_candidate
        exchange = promotion._atomic_exchange
        probe = candidates.verify_catalog

        def write(*args, **kwargs):
            record = save(*args, **kwargs)
            catalog = record.get('catalog') or {}
            if ((stage == 'receipt' and catalog.get('verified')) or
                    (stage == 'rejected' and 'catalog_probe_error' in catalog.get('reason', '')) or
                    (stage == 'published' and record.get('status') == 'applied_verified')):
                raise KeyboardInterrupt
            return record

        def move(*args, **kwargs):
            result = exchange(*args, **kwargs)
            if stage == 'swap':
                raise KeyboardInterrupt
            return result

        def inspect(*args, **kwargs):
            if stage == 'before_probe':
                raise KeyboardInterrupt
            if stage == 'rejected':
                raise ValueError('catalog unavailable')
            result = probe(*args, **kwargs)
            if stage == 'after_probe':
                raise KeyboardInterrupt
            return result

        with (patch.object(candidates, '_save_candidate', side_effect=write),
              patch.object(promotion, '_atomic_exchange', side_effect=move),
              patch.object(candidates, 'verify_catalog', side_effect=inspect), self.assertRaises(KeyboardInterrupt)):
            self.fx.review(1)
        self.path, = [p for p in (self.state / 'candidates').glob('*/candidate.json')
                      if (read_json(p).get('verification') or {}).get('reason') == 'native_selection_gain']
        record = read_json(self.path)
        self.assertEqual(self.exchange.call_count, 1)
        self.assertEqual(tree_hash(self.live), record['candidate_hash'])
        self.assertNotEqual(tree_hash(self.live), self.selection.before)
        clients = len(self.selection.auto['harnesses'])
        self.assertEqual(self.calls(), (1, 4 * clients, 18 * clients, 1))
        self.protected = self.holdout()
        self.assertEqual(len(self.protected), 1)
        return record

    def finish(self, stage, probes=1):
        staged = self.interrupt(stage)
        item, = self.fx.review(1)['items']
        self.assertEqual(item['status'], 'description_applied', item.get('reason'))
        self.assertEqual(item['candidate_id'], staged['id'])
        self.assertEqual(item['published_hash'], tree_hash(self.live))
        self.assertEqual(item['selection'], read_json(Path(staged['verification']['report'])))
        self.assertTrue(item['verification']['codex']['complete'])
        final = read_json(self.path)
        self.assertEqual(final['status'], 'applied_verified')
        self.assertTrue(final['catalog']['verified'])
        self.assertEqual(final['publication']['origin'], 'periodic')
        self.assertEqual(final['publication']['before_hash'], self.selection.before)
        self.assertEqual(final['publication']['after_hash'], staged['candidate_hash'])
        self.assertEqual(self.fx.review(1)['items'], [item])
        self.assertEqual(read_json(self.path), final)
        self.assertEqual(self.probe.call_count, probes)
        self.assertEqual(self.exchange.call_count, 1)
        self.assertEqual(self.calls(), (1, 4, 18, 1))
        self.assertEqual(self.holdout(), self.protected)
        with learning.connection(self.config) as db:
            seen = list(db.execute("SELECT completed FROM learning_periodic_seen WHERE event_id LIKE 'description:%'"))
            self.assertEqual([r[0] for r in seen], [1])

    def test_interruption_after_exchange_before_candidate_update(self):
        self.finish('swap')

    def test_interruption_before_native_confirmation(self):
        self.finish('before_probe')

    def test_unrecorded_catalog_result_requires_one_fresh_check(self):
        self.finish('after_probe', probes=2)

    def test_saved_result_needs_no_second_probe(self):
        self.finish('receipt')

    def test_completed_publication_only_needs_bookkeeping(self):
        self.finish('published')

    def enable_opencode(self):
        self.selection.auto['harnesses']['opencode'] = {'model': 'fixture/executor'}
        self.fx.enroll()
        self.config = learning.config_for(self.fx.project)

    def without_opencode(self, *, first_available=False):
        from scripts import learning_dispatch

        unavailable = [None, RuntimeError] if first_available else RuntimeError
        with (learning.connection(self.config) as db, learning_dispatch.automatic(self.config, db, background=True),
              patch('scripts.scheduler_opencode.snapshot_command', side_effect=unavailable) as runner):
            report = self.fx.review(1)
            return report['items'][0], runner.call_count

    def test_missing_opencode_still_defers_a_new_selection(self):
        self.enable_opencode()
        item, checks = self.without_opencode()
        self.assertEqual(item['status'], 'opencode_unavailable')
        self.assertFalse(item.get('finished'))
        self.assertGreater(checks, 0)
        self.assertEqual(self.calls(), (0, 0, 0, 0))
        self.assertEqual(self.exchange.call_count, 0)

    def test_confirm_both_saved_catalog_results_without_opencode(self):
        self.enable_opencode()
        record = self.interrupt('receipt')
        self.assertEqual(len(record['catalog']['native_probes']), 2)
        for _ in range(2):
            item, checks = self.without_opencode()
            self.assertEqual(item['status'], 'description_applied', item.get('reason'))
            self.assertEqual(checks, 0)
            self.assertTrue(item['finished'])
        final = read_json(self.path)
        self.assertEqual(final['status'], 'applied_verified')
        self.assertEqual(final['catalog'], record['catalog'])
        self.assertEqual((self.probe.call_count, self.exchange.call_count), (1, 1))
        self.assertEqual(self.calls(), (1, 8, 36, 1))

    def test_saved_confirmation_is_not_partial_ab_when_opencode_disappears(self):
        self.enable_opencode()
        self.interrupt('receipt')
        item, checks = self.without_opencode(first_available=True)
        self.assertEqual(item['status'], 'description_applied', item.get('reason'))
        self.assertEqual(checks, 0)
        self.assertEqual(read_json(self.path)['status'], 'applied_verified')
        self.assertEqual((self.probe.call_count, self.exchange.call_count), (1, 1))
        self.assertEqual(self.calls(), (1, 8, 36, 1))

    def test_missing_opencode_still_defers_an_unfinished_catalog_check(self):
        self.enable_opencode()
        record = self.interrupt('before_probe')
        for _ in range(2):
            item, checks = self.without_opencode()
            self.assertEqual(item['status'], 'opencode_unavailable', item.get('reason'))
            self.assertFalse(item.get('finished'))
            self.assertGreater(checks, 0)
            self.assertEqual(read_json(self.path), record)
            self.assertEqual(self.probe.call_count, 0)
        self.assertEqual(self.fx.review(1)['items'][0]['status'], 'description_applied')
        self.assertEqual((self.probe.call_count, self.exchange.call_count), (1, 1))
        self.assertEqual(self.calls(), (1, 8, 36, 1))

    def test_restore_rejected_description_without_opencode(self):
        self.enable_opencode()
        self.interrupt('rejected')
        for _ in range(2):
            item, checks = self.without_opencode()
            self.assertEqual(item['status'], 'blocked')
            self.assertEqual(checks, 0)
            self.assertEqual(tree_hash(self.live), self.selection.before)
            self.assertEqual(read_json(self.path)['status'], 'rolled_back')
        self.assertEqual((self.probe.call_count, self.exchange.call_count), (0, 2))
        self.assertEqual(self.calls(), (1, 8, 36, 1))

    def test_check_failure_restores_original_once(self):
        self.interrupt()
        self.probe.side_effect = ValueError('unavailable')
        for _ in range(2):
            self.assertEqual(self.fx.review(1)['items'][0]['status'], 'blocked')
            self.assertEqual(tree_hash(self.live), self.selection.before)
            self.assertEqual(read_json(self.path)['status'], 'rolled_back')
        self.assertEqual(self.exchange.call_count, 2)
        self.assertEqual(self.probe.call_count, 1)
        self.assertEqual(self.calls(), (1, 4, 18, 1))

    def test_saved_rejection_cannot_be_retried_as_pending(self):
        self.interrupt('rejected')
        self.fx.review(1)
        self.assertEqual(tree_hash(self.live), self.selection.before)
        self.assertEqual(read_json(self.path)['status'], 'rolled_back')
        self.assertEqual(self.exchange.call_count, 2)
        self.probe.assert_not_called()
        self.assertEqual(self.calls(), (1, 4, 18, 1))

    def test_interruption_after_restore_never_restarts_selection(self):
        rollback = candidates._rollback_candidate

        def stop(*args, **kwargs):
            rollback(*args, **kwargs)
            raise KeyboardInterrupt

        self.probe.side_effect = ValueError('catalog unavailable')
        with patch.object(candidates, '_rollback_candidate', side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.fx.review(1)
        self.probe.side_effect = None
        for _ in range(2):
            self.assertEqual(self.fx.review(1)['items'][0]['status'], 'blocked')
            self.assertEqual(tree_hash(self.live), self.selection.before)
        self.assertEqual(self.calls(), (1, 4, 18, 1))
        self.assertEqual(self.exchange.call_count, 2)
        self.assertEqual(self.probe.call_count, 1)

    def test_saved_catalog_needs_one_result_from_each_approved_client(self):
        self.enable_opencode()
        record = self.interrupt('receipt')
        for probe in record['catalog']['native_probes']:
            probe['harness'] = 'codex'
        write_json(self.path, record)
        self.probe.reset_mock()
        self.assert_preserved()

    def test_saved_catalog_does_not_count_an_unidentified_result(self):
        record = self.interrupt('receipt')
        record['catalog']['native_probes'][0].pop('harness', None)
        write_json(self.path, record)
        self.probe.reset_mock()
        self.assert_preserved()

    def test_saved_catalog_must_confirm_the_same_version(self):
        record = self.interrupt('receipt')
        record['catalog']['loaded_hash'] = self.selection.before
        write_json(self.path, record)
        self.probe.reset_mock()
        self.assert_preserved()

    def test_owner_restore_before_confirmation_is_not_an_invitation_to_publish(self):
        record = self.interrupt('swap')
        source = Path(record['verification']['report']).parent / 'source' / self.live.name
        (self.live / 'SKILL.md').write_bytes((source / 'SKILL.md').read_bytes())
        self.assertEqual(tree_hash(self.live), self.selection.before)
        self.assert_preserved()

    def test_mode_change_is_preserved(self):
        self.interrupt()
        skill = self.live / 'SKILL.md'
        skill.chmod(skill.stat().st_mode ^ 0o100)
        changed = skill.stat().st_mode
        self.assert_preserved()
        self.assertEqual(skill.stat().st_mode, changed)

    def test_revoked_auto_apply_cannot_resume_the_publication(self):
        self.interrupt()
        self.selection.auto['auto_apply'] = False
        self.fx.enroll()
        for _ in range(2):
            self.assertEqual(self.fx.review(1)['status'], 'stale_policy')
        self.assertEqual(self.calls(), (1, 4, 18, 1))
        self.assertEqual(self.exchange.call_count, 1)
        self.probe.assert_not_called()
        self.assertNotIn('publication', read_json(self.path))

    def change_during_confirmation(self, action, *, resuming):
        if resuming:
            self.interrupt()
        check = self.verify

        def intervene(*args, **kwargs):
            result = check(*args, **kwargs)
            if action == 'pin':
                learning_curator.pin(root=self.fx.project, skill=self.live.name,
                                     source=self.live.relative_to(self.fx.project).as_posix())
            elif action == 'replace':
                before = self.fx.home / 'before'
                self.live.rename(before)
                shutil.copytree(before, self.live)
            else:
                skill = self.live / 'SKILL.md'
                skill.chmod(skill.stat().st_mode ^ 0o020)
            return result

        self.probe.side_effect = intervene
        for _ in range(2):
            self.assertEqual(self.fx.review(1)['items'][0]['status'], 'blocked')
        path, = (self.state / 'candidates').glob('*/candidate.json')
        record = read_json(path)
        if action == 'pin':
            self.assertTrue(learning_curator.pinned_source(self.fx.project, self.live))
        elif action == 'replace':
            self.assertNotEqual(promotion.directory_identity(self.live), record['promotion']['directory_identity'])
        else:
            self.assertNotEqual(promotion.tree_modes(self.live), record['candidate_modes'])
        self.assertEqual(tree_hash(self.live), record['candidate_hash'])
        self.assertNotIn('publication', record)
        self.assertEqual(self.exchange.call_count, 1)
        self.assertEqual(self.probe.call_count, 1)
        self.assertEqual(self.calls(), (1, 4, 18, 1))

    def test_owner_pin_during_the_first_native_check(self):
        self.change_during_confirmation('pin', resuming=False)

    def test_owner_pin_during_resumed_native_check(self):
        self.change_during_confirmation('pin', resuming=True)

    def test_owner_replacement_during_the_first_native_check(self):
        self.change_during_confirmation('replace', resuming=False)

    def test_owner_replacement_during_resumed_native_check(self):
        self.change_during_confirmation('replace', resuming=True)

    def test_owner_mode_change_during_the_first_native_check(self):
        self.change_during_confirmation('mode', resuming=False)

    def test_owner_mode_change_during_resumed_native_check(self):
        self.change_during_confirmation('mode', resuming=True)

    def published_only(self):
        self.selection.auto['periodic_review']['include_existing'] = False
        self.fx.enroll()
        self.config = learning.config_for(self.fx.project)
        prior = self.fx.publish('Use the word correct for a validation fixture.')
        self.assertEqual(self.fx.review(20)['items'][0]['status'], 'audited')
        self.exchange.reset_mock()
        return prior

    def test_published_only_after_swap(self):
        self.published_only()
        self.finish('before_probe')

    def test_published_only_after_catalog_receipt(self):
        self.published_only()
        self.finish('receipt')

    def test_published_only_after_commit(self):
        self.published_only()
        self.finish('published')

    def test_published_only_rechecks_eligibility_before_any_new_selection(self):
        prior = self.published_only()
        with (patch('scripts.learning_description.review', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.fx.review(1)
        candidates.rollback_candidate(candidate_id=prior['id'], state_dir=self.state)
        item, = self.fx.review(1)['items']
        self.assertEqual(item['status'], 'blocked')
        self.assertIn('existing skills', item['reason'])
        self.assertEqual(self.calls(), (0, 0, 0, 0))
        self.probe.assert_not_called()

    def assert_preserved(self):
        current = tree_hash(self.live)
        record = read_json(self.path)
        item, = self.fx.review(1)['items']
        self.assertEqual(item['status'], 'blocked')
        clients = len(self.selection.auto['harnesses'])
        self.assertEqual(self.calls(), (1, 4 * clients, 18 * clients, 1))
        self.assertEqual(tree_hash(self.live), current)
        self.assertEqual(read_json(self.path), record)
        self.probe.assert_not_called()
        self.assertEqual(self.exchange.call_count, 1)
        self.assertEqual(self.holdout(), self.protected)

    def test_pin_after_exchange_is_respected(self):
        self.interrupt()
        learning_curator.pin(root=self.fx.project, skill=self.live.name,
                             source=self.live.relative_to(self.fx.project).as_posix())
        self.assert_preserved()

    def test_owner_edit_is_preserved(self):
        self.interrupt()
        (self.live / 'SKILL.md').write_text('Owner edit')
        self.assert_preserved()

    def test_owner_replacement_with_identical_bytes_is_preserved(self):
        self.interrupt()
        other = self.live.with_name('before-replacement')
        self.live.rename(other)
        shutil.copytree(other, self.live)
        self.assert_preserved()

    def test_manual_adoption_is_preserved(self):
        record = self.interrupt()
        record['promotion']['manual_adoption'] = True
        write_json(self.path, record)
        self.assert_preserved()

    def test_edited_validation_result_cannot_complete(self):
        record = self.interrupt()
        data = Path(record['verification']['report']).parent / 'probes.json'
        data.write_text('{}')
        self.assert_preserved()
