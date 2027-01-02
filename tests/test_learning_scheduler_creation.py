"""Revocation after a real automatic creation swap, without provider calls."""
from contextlib import closing
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_batch, learning_candidates as candidates
from scripts import learning_curator, learning_promotion, learning_scheduler as scheduler
from scripts.learning_publications import publication_window_ms
from scripts.utils import write_json


class WorkerCrash(BaseException):
    pass


class SchedulerCreationRecoveryTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {'HOME': str(home)}))
        self.root = home / 'project'
        self.root.mkdir()
        self.state = learning.learning_state(self.root)
        self.state.mkdir(parents=True, mode=0o700)
        (self.state / 'batch.lock').touch()
        self.journal = self.state / 'journal.sqlite'
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.executescript(learning_batch.SCHEMA)
            db.execute("INSERT INTO learning_batches VALUES (1,'running','now','now','{}',NULL,NULL,'scheduled')")
            db.execute("INSERT INTO learning_batch_items (batch_id,ordinal,operation,name,topic,source_table,row_ids,"
                       "status,updated_at) VALUES (1,0,'create','report-owners','report owners','observations','[1]',"
                       "'running','now')")
        self.cid = 'auto-1-1234567890abcdef'
        self.target = self.root / '.agents/skills/report-owners'
        self.attempt = self.state / 'batches/1/report-owners'
        self.intent = self.attempt / 'publication-intent.json'
        self.identity = {'root': str(self.root), 'state': str(self.state), 'profile': None, 'journal_kind': 'project'}
        scheduler.registry.confirm_project(self.root)
        self.enterContext(patch.object(scheduler, '_current', return_value=None))

    def _apply(self, *, manual=False, crash=True, crash_at_rename=False, probe_error=None):
        content = self.attempt / 'content'
        content.mkdir(parents=True, exist_ok=True)
        (content / 'SKILL.md').write_text('---\nname: report-owners\ndescription: Report owners.\n---\nReport owners.\n')
        directory = self.state / 'candidates' / self.cid
        if not directory.is_dir():
            record = candidates.stage_candidate(content_path=content, state_dir=self.state,
                                                project_root=self.root, name='report-owners', candidate_id=self.cid)
            report = self.attempt / 'verification-codex-1/benchmark.json'
            report.parent.mkdir()
            report.write_text('{}\n')
            passing = {'trusted_pass': True, 'report': str(report),
                       'report_hash': sha256(report.read_bytes()).hexdigest()}
            record['verification'] = {**passing, 'workspace': str(report.parent),
                                      'candidate_hash': record['candidate_hash'], 'source_hash': None}
            candidates._save_candidate(self.state, self.cid, record, record['record_revision'])
            write_json(self.intent, {'schema_version': 1, 'candidate_id': self.cid,
                                     'candidate_hash': record['candidate_hash'], 'passed_ab': True,
                                     'trigger_validation': 'passed', 'protected_cases': [],
                                     'verification_results': [{**passing, 'harness': 'codex'}]})

        def catalog(path, *, harness):
            if probe_error:
                self._replace_with_identical_copy(path)
                raise ValueError('Synthetic catalog error')
            if crash and not crash_at_rename:
                raise WorkerCrash
            return {'harness': harness, 'path': str(path), 'hash': learning_promotion._tree_hash(path)}

        rename = candidates._rename_noreplace

        def crash_after_rename(source, target):
            rename(source, target)
            raise WorkerCrash

        with patch.object(candidates, '_rename_noreplace',
                          side_effect=crash_after_rename if crash_at_rename else rename):
            args = dict(candidate_id=self.cid, state_dir=self.state, project_root=self.root, manual=manual,
                        origin=None if manual else 'scheduled', catalog_probe=catalog, harness='codex',
                        publication_state=None if manual else self.state)
            if crash:
                with self.assertRaises(WorkerCrash):
                    candidates.apply_candidate(**args)
            elif probe_error:
                with self.assertRaisesRegex(ValueError, probe_error):
                    candidates.apply_candidate(**args)
            else:
                candidates.apply_candidate(**args)
        self.assertTrue(self.target.is_dir())

    def _recover(self, *, dry_run=False):
        return scheduler._recover_revoked_publication(self.identity, dry_run=dry_run)['reason']

    def test_creation_keeps_the_exchange_time_across_a_crash_after_rename(self):
        self._apply(crash_at_rename=True)
        pending, _ = candidates.load_candidate(candidate_id=self.cid, state_dir=self.state)
        self.assertIsNone(publication_window_ms(pending))
        self._apply(crash=False)
        final, _ = candidates.load_candidate(candidate_id=self.cid, state_dir=self.state)
        self.assertIsNotNone(publication_window_ms(final))
        self.assertEqual(final['publication']['created_at'], pending['promotion']['timestamp'])
        self.assertEqual(final['promotion']['timestamp'], pending['promotion']['timestamp'])

    def test_creation_does_not_invent_an_exchange_time_for_a_legacy_installation(self):
        self._apply(crash_at_rename=True)
        pending, _ = candidates.load_candidate(candidate_id=self.cid, state_dir=self.state)
        pending['promotion'].pop('timestamp', None)
        candidates._save_candidate(self.state, self.cid, pending, pending['record_revision'])
        self._apply(crash=False)
        final, _ = candidates.load_candidate(candidate_id=self.cid, state_dir=self.state)
        self.assertEqual(final['status'], 'applied_verified')
        self.assertIsNone(publication_window_ms(final))

    def test_explicit_origin_does_not_make_manual_recovery_automatic(self):
        self._apply(crash_at_rename=True)

        def catalog(path, *, harness):
            return {'harness': harness, 'path': str(path), 'hash': learning_promotion._tree_hash(path)}

        final = candidates.apply_candidate(
            candidate_id=self.cid, state_dir=self.state, project_root=self.root,
            manual=True, origin='reflect', harness='codex', catalog_probe=catalog)
        self.assertEqual(final['publication']['origin'], 'reflect')
        self.assertEqual(final['status'], 'applied_verified')
        self.assertIsNotNone(publication_window_ms(final))
        publication, = learning_curator._candidate_provenance(self.root, self.state)
        self.assertIsNone(publication['automatic_confirmed_ms'])

    def test_publication_revoked_while_background_work_is_still_allowed(self):
        self._apply(crash_at_rename=True)
        config = {'root': self.root, 'state': self.state, 'activity_v1': True, 'continuous_v1': True,
                  'automation': {'reflect': True, 'create': True, 'auto_apply': False,
                                 'ab_before_apply': True, 'scheduler': {'enabled': True}},
                  'learning_permissions': {'background': True, 'publication': False}}
        registry = {scheduler.registry.key(self.identity): self.identity}
        with (patch.object(scheduler, '_current', return_value=config),
              patch.object(scheduler, '_update'),
              patch.object(scheduler, '_inspect', return_value={'reason': 'not_due'}) as run):
            self.assertEqual('would_check_publication_recovery', scheduler._tick(registry, dry_run=True)[0]['reason'])
            self.assertTrue(self.target.is_dir())
            self.assertEqual('publication_rolled_back', scheduler._tick(registry, dry_run=False)[0]['reason'])
            self.assertFalse(self.target.exists())
            run.assert_not_called()
            self.assertEqual('not_due', scheduler._tick(registry, dry_run=False)[0]['reason'])
            run.assert_called_once()

    def test_unresolved_manual_application_does_not_starve_permitted_background_work(self):
        self._apply(crash_at_rename=True)
        self._apply(manual=True)
        config = {'root': self.root, 'state': self.state, 'activity_v1': True, 'continuous_v1': True,
                  'automation': {'reflect': True, 'create': True, 'auto_apply': False,
                                 'ab_before_apply': True, 'scheduler': {'enabled': True}},
                  'learning_permissions': {'background': True, 'publication': False}}
        registry = {scheduler.registry.key(self.identity): self.identity}
        with (patch.object(scheduler, '_current', return_value=config),
              patch.object(scheduler, '_update'),
              patch.object(scheduler, '_inspect', return_value={'reason': 'ready'}),
              patch.object(learning, 'wake', return_value=object()) as launch):
            report, = scheduler._tick(registry, dry_run=False)
            self.assertEqual('started', report['reason'])
            self.assertEqual('publication_recovery_blocked', report['publication_recovery'])
            launch.assert_called_once_with(config, scheduler=True)
        self.assertTrue(self.target.is_dir())
        self.assertEqual('applying', candidates.load_candidate(candidate_id=self.cid, state_dir=self.state)[0]['status'])

    def test_rolls_back_after_swap_before_candidate_record_write(self):
        self._apply(crash_at_rename=True)
        self.assertEqual(self._recover(dry_run=True), 'would_check_publication_recovery')
        self.assertTrue(self.target.is_dir())
        self.assertEqual(self._recover(), 'publication_rolled_back')
        self.assertFalse(self.target.exists())
        self.assertEqual(candidates.load_candidate(candidate_id=self.cid, state_dir=self.state)[0]['status'],
                         'rolled_back')
        self.assertEqual(self._recover(), 'policy_unavailable_or_disabled')

    def test_rolls_back_while_native_probe_is_pending(self):
        self._apply()
        self.assertEqual(self._recover(), 'publication_rolled_back')
        self.assertFalse(self.target.exists())

    def test_preserves_owner_changes(self):
        self._apply()
        (self.target / 'SKILL.md').write_text('Owner edit\n')
        self.assertEqual(self._recover(), 'publication_recovery_blocked')
        self.assertEqual((self.target / 'SKILL.md').read_text(), 'Owner edit\n')

    def test_preserves_owner_permission_changes(self):
        self._apply()
        # A private umask can already produce 0700. Toggle owner write explicitly.
        changed_mode = (self.target.stat().st_mode & 0o777) ^ 0o200
        self.target.chmod(changed_mode)
        self.assertEqual(self._recover(), 'publication_recovery_blocked')
        self.assertEqual(self.target.stat().st_mode & 0o777, changed_mode)

    def _replace_with_identical_copy(self, path):
        backup = path.with_name(path.name + '.original')
        path.rename(backup)
        shutil.copytree(backup, path)
        self.assertNotEqual(path.stat().st_ino, backup.stat().st_ino)
        self.assertEqual(learning_promotion._tree_hash(path), learning_promotion._tree_hash(backup))
        self.assertEqual(learning_promotion.tree_modes(path), learning_promotion.tree_modes(backup))

    def test_preserves_an_identical_replacement_after_publication_rename(self):
        self._apply(crash_at_rename=True)
        self._replace_with_identical_copy(self.target)
        self.assertEqual(self._recover(), 'publication_recovery_blocked')
        self.assertTrue(self.target.is_dir())

    def test_probe_error_preserves_an_identical_replacement(self):
        self._apply(crash=False, probe_error='rollback_identity_mismatch')
        self.assertEqual(self._recover(), 'publication_recovery_blocked')
        self.assertTrue(self.target.is_dir())

    def test_preserves_an_identical_replacement_during_rollback_rename(self):
        self._apply()
        rename = candidates._rename_noreplace

        def replace_before_rename(source, target):
            if source == self.target:
                self._replace_with_identical_copy(source)
            rename(source, target)

        with patch.object(candidates, '_rename_noreplace', side_effect=replace_before_rename):
            self.assertEqual(self._recover(), 'publication_recovery_blocked')
        self.assertTrue(self.target.is_dir())
        self.assertEqual(self._recover(), 'publication_recovery_blocked')

    def test_waits_for_an_active_batch(self):
        self._apply()
        with (self.state / 'batch.lock').open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self._recover(), 'worker_busy')
            self.assertTrue(self.target.is_dir())
        self.assertEqual(self._recover(), 'publication_rolled_back')

    def test_resumes_after_rollback_rename(self):
        self._apply()
        rename = candidates._rename_noreplace

        def crash_after_rename(source, target):
            rename(source, target)
            raise WorkerCrash

        with patch.object(candidates, '_rename_noreplace', side_effect=crash_after_rename):
            with self.assertRaises(WorkerCrash):
                self._recover()
        record, _ = candidates.load_candidate(candidate_id=self.cid, state_dir=self.state)
        self.assertEqual(record['status'], 'rolling_back')
        self.assertTrue(Path(record['rollback_stage']).is_dir())
        self.assertFalse(self.target.exists())
        self.assertEqual(self._recover(), 'publication_rolled_back')
        self.assertFalse(Path(record['rollback_stage']).exists())

    def test_preserves_an_identical_replacement_after_rollback_rename(self):
        self._apply()
        rename = candidates._rename_noreplace

        def crash_after_rename(source, target):
            rename(source, target)
            raise WorkerCrash

        with patch.object(candidates, '_rename_noreplace', side_effect=crash_after_rename):
            with self.assertRaises(WorkerCrash):
                self._recover()
        record, _ = candidates.load_candidate(candidate_id=self.cid, state_dir=self.state)
        archive = Path(record['rollback_stage'])
        self._replace_with_identical_copy(archive)
        self.assertEqual(self._recover(), 'publication_recovery_blocked')
        with self.assertRaisesRegex(ValueError, 'rollback_identity_mismatch'):
            candidates.rollback_candidate(candidate_id=self.cid, state_dir=self.state,
                                          require_directory_identity=True)
        self.assertFalse(self.target.exists())
        self.assertTrue(archive.is_dir())

    def test_preserves_legacy_publication_without_origin(self):
        self._apply()
        record, _ = candidates.load_candidate(candidate_id=self.cid, state_dir=self.state)
        record['promotion'].pop('origin')
        candidates._save_candidate(self.state, self.cid, record, record['record_revision'])
        self.assertEqual(self._recover(), 'publication_recovery_blocked')
        self.assertTrue(self.target.is_dir())

    def test_preserves_legacy_publication_without_directory_identity(self):
        self._apply()
        record, _ = candidates.load_candidate(candidate_id=self.cid, state_dir=self.state)
        record['promotion'].pop('directory_identity')
        candidates._save_candidate(self.state, self.cid, record, record['record_revision'])
        self.assertEqual(self._recover(), 'publication_recovery_blocked')
        self.assertTrue(self.target.is_dir())

    def test_requires_matching_running_batch_item(self):
        self._apply()
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute("UPDATE learning_batch_items SET status='done'")
        self.assertEqual(self._recover(), 'publication_recovery_blocked')
        self.assertTrue(self.target.is_dir())

    def test_requires_safe_intent(self):
        self._apply()
        replacement = self.root / 'unrelated-intent.json'
        self.intent.rename(replacement)
        self.intent.symlink_to(replacement)
        self.assertEqual(self._recover(), 'publication_recovery_blocked')
        self.assertTrue(self.target.is_dir())

    def test_preserves_interrupted_manual_application_with_matching_intent(self):
        self._apply(manual=True)
        self.assertEqual(self._recover(), 'publication_recovery_blocked')
        self.assertTrue(self.target.is_dir())

    def test_preserves_manual_adoption_of_interrupted_automatic_application(self):
        self._apply(crash_at_rename=True)
        self._apply(manual=True)
        self.assertEqual(self._recover(), 'publication_recovery_blocked')
        self.assertTrue(self.target.is_dir())

    def test_preserves_completed_publication(self):
        self._apply(crash=False)
        self.assertEqual(self._recover(), 'policy_unavailable_or_disabled')
        self.assertTrue(self.target.is_dir())

    def test_explicit_rollback_still_accepts_an_identical_copy(self):
        self._apply(crash=False)
        self._replace_with_identical_copy(self.target)
        result = candidates.rollback_candidate(candidate_id=self.cid, state_dir=self.state)
        self.assertEqual(result['status'], 'rolled_back')
        self.assertFalse(self.target.exists())
