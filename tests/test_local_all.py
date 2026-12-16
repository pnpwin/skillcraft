import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import learning, learning_automation, learning_defaults, learning_periodic, learning_worker
from scripts.utils import tree_hash, write_json
from tests import test_learning_task_review as fixtures


class LocalAllTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.TaskReviewTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.fx.policy.pop('selection')
        self.fx.policy['automation'].pop('ab_before_apply')

    def make_skill(self, root, name, directory='.agents/skills'):
        path = root / directory / name
        path.mkdir(parents=True)
        (path / 'SKILL.md').write_text(self.fx.document(self.fx.old).replace('report-owners', name))
        return path

    def status(self, project):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(learning.main(['status', str(project)]), 0)
        return json.loads(out.getvalue())

    def test_new_and_existing_skills_enter_reflect_and_periodic_without_datasets(self):
        fx = self.fx
        fx.enable(existing=True, native=False)
        self.assertEqual(fx.config['selection'], 'all')
        self.assertFalse(fx.config['automation']['ab_before_apply'])
        self.assertEqual(fx.config['approval'], {})
        fx.capture('red')
        fx.capture('blue')
        fx.batch()
        self.assertIn('reflect', fx.calls)
        draft, = learning.staged_candidates(fx.config['state'])
        self.assertEqual(draft['status'], 'staged')
        self.make_skill(fx.project, 'added-later', '.opencode/skills')
        current = learning.config_for(fx.project)
        self.assertEqual(self.status(fx.project)['approved_skills'], ['added-later', 'report-owners'])
        self.assertEqual(set(dict(learning_periodic._active_sources(current))), {'report-owners', 'added-later'})
        self.assertEqual(json.loads((fx.project / learning.CONFIG).read_bytes()), fx.policy)

    def test_checked_revision_uses_default_policy_and_reaches_catalog(self):
        self.fx.check_later_checked_proposal(existing=True)

    def test_root_approval_only_allows_capture(self):
        fx = self.fx
        outside = self.make_skill(Path.home(), 'external', 'outside')
        alias = fx.skill.parent / outside.name
        alias.parent.mkdir(parents=True)
        alias.symlink_to(outside, target_is_directory=True)
        fx.policy['selection'] = 'all'
        fx.policy['automation']['ab_before_apply'] = False
        fx.policy['linked_skill_roots'] = [str(outside.parent)]
        fx.enable(existing=True, native=False)
        self.assertEqual(set(fx.config['skills']), {'report-owners', 'external'})
        preview = {item['skill']: item['state'] for item in learning.learning_view(fx.config)['preview']}
        self.assertEqual(preview, {'report-owners': 'scheduled', 'external': 'capture_only'})
        self.assertEqual(self.status(fx.project)['approved_skills'], ['report-owners'])
        self.assertEqual(set(dict(learning_periodic._active_sources(fx.config))), {'report-owners'})
        settings = fx.config['skills']['external']
        with patch.object(learning_worker, 'tree_hash', side_effect=AssertionError):
            result = learning_worker.scheduled_revision(fx.config, fx.db, 'external', settings, [], 1)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(fx.calls, [])

    def test_default_skips_links_ambiguous_names_and_exclusions(self):
        fx = self.fx
        outside = self.make_skill(Path.home(), 'external', 'outside')
        self.make_skill(fx.project, 'private')
        self.make_skill(fx.project, 'duplicate')
        self.make_skill(fx.project, 'duplicate', '.codex/skills')
        (fx.skill.parent / outside.name).symlink_to(outside, target_is_directory=True)
        indirect = fx.skill.parent / 'indirect'
        indirect.mkdir()
        (indirect / 'SKILL.md').symlink_to(outside / 'SKILL.md')
        fx.policy['exclude'] = ['private']
        fx.enable(existing=True, native=False)
        self.assertEqual(set(fx.config['skills']), {'report-owners'})
        self.assertEqual(self.status(fx.project)['approved_skills'], ['report-owners'])

    def test_nested_link_disqualifies_a_local_snapshot_on_next_check(self):
        fx = self.fx
        fx.enable(existing=True, native=False)
        self.assertEqual(self.status(fx.project)['approved_skills'], ['report-owners'])
        refs = fx.skill / 'references'
        refs.mkdir()
        (refs / 'other.md').symlink_to(fx.project / learning.CONFIG)
        self.assertEqual(self.status(fx.project)['approved_skills'], [])
        self.assertEqual(list(learning_periodic._active_sources(fx.config)), [])

    def test_empty_map_requires_enrollment_and_explicit_never_means_all(self):
        fx = self.fx
        fx.policy['skills'] = {}
        write_json(fx.project / learning.CONFIG, fx.policy)
        self.assertIsNone(learning.config_for(fx.project))
        fx.enable(existing=True, native=False)
        self.assertEqual(self.status(fx.project)['approved_skills'], ['report-owners'])
        fx.policy['selection'] = 'explicit'
        write_json(fx.project / learning.CONFIG, fx.policy)
        self.assertIsNone(learning.config_for(fx.project))
        with self.assertRaisesRegex(ValueError, 'explicitly selected skills'):
            learning.config_for(fx.project, enrolling=True)

    def test_explicit_and_legacy_source_lists_remain_finite(self):
        fx = self.fx
        self.make_skill(fx.project, 'other')
        fx.policy['skills'] = {'report-owners': {'source': '.agents/skills/report-owners'}}
        fx.policy['automation']['create'] = False
        fx.enable(existing=True, native=False)
        for selection in (None, 'explicit'):
            with self.subTest(selection=selection):
                if selection:
                    fx.policy['selection'] = selection
                    write_json(fx.project / learning.CONFIG, fx.policy)
                config = learning.config_for(fx.project, enrolling=True)
                self.assertEqual(config['selection'], 'explicit')
                self.assertEqual(set(config['skills']), {'report-owners'})
                self.assertTrue(config['automation']['ab_before_apply'])

    def test_explicit_ab_and_publish_opt_out_survive_default_selection(self):
        self.fx.policy['automation']['ab_before_apply'] = True
        self.fx.policy['skills'] = {'report-owners': {'auto_apply': False}}
        self.fx.enable(existing=True, native=False)
        config = self.fx.config
        self.assertTrue(config['automation']['ab_before_apply'])
        settings = config['skills']['report-owners']
        self.assertFalse(settings['auto_apply'])
        row = {'version': tree_hash(self.fx.skill)}
        with patch.object(learning_worker, '_scheduled_training_evidence', return_value=[row]), \
                patch.object(learning_worker, '_scheduled_session_inputs', return_value={}), \
                patch.object(learning_worker, 'revise', return_value={'status': 'staged'}) as revise, \
                patch.object(learning_worker, 'record_revision_outcome'):
            learning_worker.scheduled_revision(config, self.fx.db, 'report-owners', settings, [row], 1)
        self.assertFalse(revise.call_args.args[2]['auto_apply'])

    def test_new_scope_without_automation_remains_capture_only(self):
        self.fx.policy.pop('automation')
        self.fx.enable(existing=True, native=False)
        self.assertEqual(self.fx.config['selection'], 'all')
        self.assertIsNone(self.fx.config['automation'])
        self.assertIsNone(learning_automation.parse_automation(self.fx.policy))

    def test_native_home_and_project_share_local_all_across_harnesses(self):
        profile = Path.home() / '.hermes'
        profile.mkdir()
        for root in (self.fx.project, Path.home()):
            local = self.make_skill(root, 'owned')
            outside = self.make_skill(root, 'elsewhere', 'elsewhere')
            (local.parent / 'elsewhere').symlink_to(outside, target_is_directory=True)
            for harness, model in [('codex', 'offline-test-model'), ('opencode', 'provider/model'),
                                   ('hermes', 'provider:offline-test-model')]:
                with self.subTest(root=root, harness=harness):
                    options = {'hermes_home': profile} if harness == 'hermes' else {}
                    learning_defaults.enroll_native_scope(root, harness, model, **options)
                    config = learning.config_for(root)
                    self.assertIn(harness, config['automation']['harnesses'])
                    self.assertEqual(config['selection'], 'all')
                    self.assertEqual(set(config['skills']), {'owned'})
                    self.assertTrue(all(config['automation'][key] for key in
                                        ('create', 'improve', 'auto_apply', 'reflect')))
                    self.assertFalse(config['automation']['ab_before_apply'])
                    self.assertTrue(config['continuous_v1'])
                    self.assertEqual(config['automation']['periodic_review']['mode'], 'improve')
                    self.assertEqual(self.status(root)['approved_skills'], ['owned'])
