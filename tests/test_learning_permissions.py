"""Operation-specific consent on real enrollment, journals and periodic review."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import learning, learning_automation as policy, learning_description
from scripts import learning_scheduler, learning_task_receipts, learning_worker
from scripts.utils import tree_hash, write_json
from tests import test_learning_description as fixtures


class EnrollmentPermissionsTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home)}))
        self.root = self.home / 'workspace'
        self.root.mkdir(mode=0o700)
        self.enterContext(patch.object(learning, 'wake'))

    def command(self, *args):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(0, learning.main(list(map(str, args))))
        return json.loads(output.getvalue())

    def test_hermes_enrolls_both_scopes_and_revocation_stops_periodic_dispatch(self):
        profile = self.home / 'hermes'
        profile.mkdir(mode=0o700)
        enabled = self.command('--hermes-home', profile, 'enable', self.root,
                               '--harness', 'hermes', '--model', 'test:model')
        scopes = learning_scheduler.tick(dry_run=True)['scopes']
        self.assertCountEqual([row['journal_kind'] for row in scopes], ['project', 'hermes'])
        self.assertNotEqual(enabled['journal'], enabled['hermes_journal'])
        args = ('periodic-turn', self.root, 'room', '1')
        self.assertFalse(self.command('--hermes-home', self.home / 'other', *args)['scheduled'])
        (Path(enabled['hermes_journal']) / 'enabled').unlink()
        self.assertFalse(self.command('--hermes-home', profile, *args)['scheduled'])
        learning.wake.assert_not_called()
        self.assertIsNotNone(learning_scheduler._load(self.root, None))
        self.assertIsNone(learning_scheduler._load(self.root, profile))

    def test_managed_permissions_are_revocable_without_expanding_authored_grants(self):
        from scripts.learning_defaults import PREFERENCES, enroll_native_scope

        self.assertEqual(self.root, enroll_native_scope(self.root, 'codex', 'test-model'))
        initial = learning.config_for(self.root)
        self.assertTrue(learning_scheduler.status(initial)['registered'])
        prefs = self.home / PREFERENCES
        prefs.parent.mkdir(exist_ok=True, parents=True)
        write_json(prefs, {'permissions': {'capture': False, 'background': False, 'publication': False}})
        restricted = learning.config_for(self.root)
        self.assertEqual('managed', policy.permission_status(restricted)['source'])
        self.assertNotEqual(initial['fingerprint'], restricted['fingerprint'])
        self.assertEqual([], restricted['sources'])
        self.assertFalse(restricted['automation']['auto_apply'])
        self.assertIsNone(learning_scheduler._load(self.root, None))
        write_json(prefs, {})
        self.assertEqual(initial['fingerprint'], learning.config_for(self.root)['fingerprint'])


class LearningPermissionsTest(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.SelectionTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.project = self.case.fx.project
        self.auto = self.case.auto

    def enroll(self, **grants):
        self.auto['permissions'] = grants
        self.case.fx.enroll()
        return learning.config_for(self.project)

    def test_retention_and_selection_matrix(self):
        self.case.approved_cases()
        cases = self.auto.pop('cases')
        self.case.observe()
        for strict in (False, True):
            for approved in (False, True):
                for capture in (None, False, True):
                    with self.subTest(strict=strict, approved=approved, capture=capture):
                        self.auto.update(ab_before_apply=strict, cases=cases if approved else {})
                        self.auto.pop('permissions', None)
                        if capture is not None:
                            self.auto['permissions'] = {'capture': capture}
                        self.case.fx.enroll()
                        config = learning.config_for(self.project)
                        expected = not strict if capture is None else capture
                        self.assertEqual(expected, learning.retain_task_content(config['automation']))
                        self.assertEqual(expected, learning_task_receipts._eligible(config))
                        with learning.connection(config) as db:
                            selected = learning_description.opportunities(config, db, {})
                        self.assertEqual(int(strict and approved), len(selected))

    def test_strict_requires_comparison_without_disabling_intake(self):
        self.case.approved_cases()
        config = self.enroll(capture=True, comparison=False, publication=True)
        self.case.observe()
        self.assertTrue(learning_task_receipts._eligible(config))
        self.assertFalse(learning_description.enabled(config))
        self.assertFalse(config['automation']['auto_apply'])
        self.case.fx.review(1)
        self.case.optimizer.assert_not_called()
        self.case.runner.assert_not_called()
        self.assertEqual(self.case.before, tree_hash(self.case.live))
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(0, learning.main(['status', str(self.project)]))
        status = json.loads(output.getvalue())
        self.assertEqual('explicit', status['permissions']['source'])
        self.assertEqual('required_comparison_disabled', status['permissions']['reasons']['publication'])
        self.assertFalse(status['scheduler']['registered'])

    def test_grants_cannot_raise_existing_ceiling(self):
        self.auto.update(auto_apply=False, ab_before_apply=False)
        config = self.enroll(comparison=True, publication=True)
        self.assertFalse(policy.permits(config, 'publication'))
        self.assertFalse(policy.permits(config, 'comparison'))
        self.assertTrue(policy.permits(config, 'background'))
        self.assertTrue(policy.permits(config, 'capture'))

    def test_capture_denied_does_not_disable_comparison_on_approved_data(self):
        self.case.approved_cases()
        config = self.enroll(capture=False, publication=False)
        self.assertFalse(learning.observe(self.project, 'codex', 'room', '1', 'user', 'Private text.', []))
        self.assertFalse(learning_task_receipts._eligible(config))
        self.assertTrue(learning_description.enabled(config))
        self.assertFalse(config['automation']['auto_apply'])
        with learning.connection(config) as db:
            self.assertEqual(0, db.execute('SELECT count(*) FROM messages').fetchone()[0])

    def test_revocation_disallows_new_worker_and_stale_policy(self):
        self.auto['scheduler']['enabled'] = True
        old = self.enroll(background=True)
        self.assertTrue(learning_scheduler.status(old)['registered'])
        self.auto['permissions']['background'] = False
        write_json(self.project / learning.CONFIG, self.case.policy)
        self.assertIsNone(learning_scheduler._load(self.project, None))
        config = self.enroll(background=False)
        self.assertNotEqual(old['fingerprint'], config['fingerprint'])
        self.assertTrue(learning.observe(self.project, 'codex', 'room', '1', 'user', 'Fixture.', []))
        self.assertIsNone(learning_scheduler.policy(config))
        with self.assertRaisesRegex(ValueError, 'disabled'):
            learning_worker.work(config)
        with patch('scripts.learning.wake') as launch:
            event, = learning_scheduler.tick()['scopes']
            self.assertEqual('policy_unavailable_or_disabled', event['reason'])
            launch.assert_not_called()

    def test_malformed_grants_fail_closed(self):
        for value in (None, [], {'capture': 1}, {'compare': True}, {'background': 'false'}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'permissions'):
                policy.parse_automation({'automation': {'permissions': value}})
