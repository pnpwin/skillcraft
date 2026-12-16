import json
import unittest
from pathlib import Path

from scripts import learning, learning_automation, learning_batch, learning_defaults
from tests import test_learning_task_review as fixtures


class InheritedImproveTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.TaskReviewTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.auto = self.fx.policy['automation']

    def test_existing_grant_keeps_inputs_and_batch_history(self):
        self.fx.enable(existing=True)
        config = self.fx.config
        policy = config['automation']
        self.assertTrue(config['periodic_inherited'])
        review = policy['periodic_review']
        self.assertEqual((review['mode'], review['interval_days'], review['max_skills_per_batch']),
                         ('improve', 1, 10))
        self.assertEqual(review['harnesses'], self.auto['harnesses'])
        self.assertNotIn('periodic_review', config['automation_inputs'])
        self.assertEqual(learning_automation.automation_approval(config), config['automation_inputs'])
        old = dict(config, automation=dict(policy), periodic_inherited=False)
        old['automation'].pop('periodic_review')
        self.assertEqual(learning_batch._scope_hash(old), learning_batch._scope_hash(config))
        self.assertNotIn('periodic_review', json.loads((self.fx.project / learning.CONFIG).read_bytes())['automation'])

    def test_implicit_strict_mode_and_permissions(self):
        self.auto.pop('ab_before_apply')
        self.auto['auto_apply'] = False
        parse = lambda: learning_automation.parse_automation(self.fx.policy)
        self.assertTrue(parse()['ab_before_apply'])
        self.assertEqual(7, parse()['periodic_review']['interval_days'])
        self.assertFalse(parse()['auto_apply'])
        self.auto['reflect'] = False
        self.assertNotIn('periodic_review', parse())
        self.auto.update(reflect=True, improve=False)
        self.assertNotIn('periodic_review', parse())

    def test_switch_only_preserves_the_inherited_improve_schedule(self):
        self.auto['periodic_review'] = {'include_existing': False}
        self.fx.enable(native=False)
        policy = self.fx.config['automation']['periodic_review']
        self.assertEqual(('improve', 1, 10), (policy['mode'], policy['interval_days'], policy['max_skills_per_batch']))
        self.assertFalse(policy['include_existing'])
        self.assertEqual(policy, self.fx.config['automation_inputs']['periodic_review'])

    def test_explicit_disabled_schedule_survives_enrollment(self):
        self.auto['periodic_review'] = {'enabled': False}
        self.fx.enable(existing=True, native=False)
        config = self.fx.config
        self.assertNotIn('periodic_review', config['automation'])
        self.assertTrue(config['automation']['reflect'])
        self.assertFalse(config['periodic_inherited'])

    def test_explicit_audit_and_validation(self):
        self.auto['periodic_review'] = {'mode': 'audit', 'interval_days': 5, 'max_skills_per_batch': 2}
        self.fx.enable(native=False)
        config = self.fx.config
        self.assertFalse(config['periodic_inherited'])
        review = config['automation_inputs']['periodic_review']
        self.assertEqual(('audit', 5, 2), (review['mode'], review['interval_days'], review['max_skills_per_batch']))
        for key in ('enabled', 'include_existing'):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                self.auto['periodic_review'] = {key: 1}
                learning_automation.parse_automation(self.fx.policy)

    def test_owner_switches_apply_to_managed_project_and_home(self):
        options = Path.home() / learning_defaults.PREFERENCES
        options.parent.mkdir(parents=True, exist_ok=True)
        for root in (self.fx.project, Path.home()):
            with self.subTest(root=root):
                options.write_text('{}')
                options.chmod(0o600)
                learning_defaults.enroll_native_scope(root, 'codex', 'offline-test-model')
                config = learning.config_for(root)
                self.assertTrue(config['managed_defaults'])
                self.assertEqual('improve', config['automation']['periodic_review']['mode'])
                options.write_text(json.dumps({'periodic_review': {'include_existing': False}}))
                current = learning.config_for(root)
                self.assertFalse(current['automation']['periodic_review']['include_existing'])
                self.assertEqual(config['fingerprint'], current['fingerprint'])
                options.write_text(json.dumps({'periodic_review': {'enabled': False}}))
                self.assertNotIn('periodic_review', learning.config_for(root)['automation'])
