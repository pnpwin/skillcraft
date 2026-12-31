import io
import json
import os
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import learning
from scripts.utils import write_json


class LearningScopeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / 'home'
        self.project = self.home / 'workspace'
        self.project.mkdir(parents=True)
        self.enterContext(patch.object(Path, 'home', return_value=self.home))

    def configure(self, root, **settings):
        write_json(root / learning.CONFIG, {'schema_version': 1, 'enabled': True, **settings})

    def enable(self, root, *options):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main([*options, 'enable', str(root)]), 0)

    def make_skill(self, root, name='demo', directory='.agents/skills'):
        source = root / directory / name
        source.mkdir(parents=True)
        (source / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: Test.\n---\n\nInstructions.\n')
        return source

    def test_candidate_limit_defaults_preserve_existing_scope_identity(self):
        from scripts.learning_automation import automatic_policy
        from scripts.learning_batch import _scope_hash

        preset = automatic_policy('project', 'codex', 'test-model')
        self.assertEqual(preset['automation']['max_candidates_per_batch'], 10)
        self.configure(self.project, selection='all', automation={'create': True})
        self.enable(self.project)
        config = learning.config_for(self.project)
        self.assertEqual(config['automation']['max_candidates_per_batch'], 10)
        previous = {**config, 'default_candidate_limit': False,
                    'automation': {**config['automation'], 'max_candidates_per_batch': 3}}
        self.assertEqual(_scope_hash(config), _scope_hash(previous))

        self.configure(self.project, selection='all', automation={'create': True, 'max_candidates_per_batch': 3})
        self.enable(self.project)
        self.assertEqual(learning.config_for(self.project)['automation']['max_candidates_per_batch'], 3)

    def test_new_automatic_policy_uses_adaptive_review_and_respects_explicit_controls(self):
        from scripts.learning_automation import options

        learning.enroll_automatic_policy(self.project, 'codex', 'test-model')
        path = self.project / learning.CONFIG
        raw = json.loads(path.read_text())
        config = learning.config_for(self.project)
        periodic = config['automation']['periodic_review']
        self.assertEqual(('improve', 1, 10), (periodic['mode'], periodic['interval_days'],
                                             periodic['max_skills_per_batch']))
        self.assertEqual(periodic, config['automation_inputs']['periodic_review'])
        controls = options(config['automation'], 'continuous_learning')
        self.assertEqual(90, controls['archive_unused_after_days'])
        for key in ('rollback_on_regression', 'merge_covered_skills', 'optimize_description'):
            self.assertIs(controls[key], True)

        automation = raw['automation']
        automation['ab_before_apply'] = True
        automation['continuous_learning'].update(
            archive_unused_after_days=None, rollback_on_regression=False,
            merge_covered_skills=False, optimize_description=False)
        write_json(path, raw)
        self.assertIsNone(learning.config_for(self.project))
        self.enable(self.project)
        config = learning.config_for(self.project)
        self.assertEqual(7, config['automation']['periodic_review']['interval_days'])
        controls = options(config['automation'], 'continuous_learning')
        self.assertIsNone(controls['archive_unused_after_days'])
        for key in ('rollback_on_regression', 'merge_covered_skills', 'optimize_description'):
            self.assertIs(controls[key], False)

        automation['continuous_learning']['archive_unused_after_days'] = 30
        write_json(path, raw)
        self.enable(self.project)
        controls = options(learning.config_for(self.project)['automation'], 'continuous_learning')
        self.assertEqual(30, controls['archive_unused_after_days'])

        automation['ab_before_apply'] = False
        automation['periodic_review']['mode'] = 'audit'
        write_json(path, raw)
        self.enable(self.project)
        self.assertEqual(7, learning.config_for(self.project)['automation']['periodic_review']['interval_days'])
        automation['periodic_review'].update(mode='improve', interval_days=5, max_skills_per_batch=4)
        write_json(path, raw)
        self.enable(self.project)
        periodic = learning.config_for(self.project)['automation']['periodic_review']
        self.assertEqual((5, 4), (periodic['interval_days'], periodic['max_skills_per_batch']))

    def test_continuous_default_and_global_switch_for_native_and_authored_scopes(self):
        from scripts.learning_defaults import PREFERENCES, enroll_native_scope
        from scripts.learning_outcomes import continuous_controls

        profile = self.home / '.hermes'
        profile.mkdir()
        managed = self.home / 'native'
        managed.mkdir()
        enroll_native_scope(managed, 'opencode', 'provider/model')
        learning.enroll_automatic_policy(self.project, 'codex', 'test-model')
        self.configure(self.home, scope='home', selection='all', automation={
            'create': True, 'reflect': True, 'harnesses': {'codex': {'model': 'test-model'}}})
        self.enable(self.home)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(0, learning.main(['--hermes-home', str(profile), 'enable', str(self.project),
                                               '--auto-import']))
        paths = [(managed, None), (self.home, None), (self.project, None), (self.project, profile)]
        from scripts.learning_batch import _scope_hash
        prior = learning.config_for(managed)
        for preference in (None, False, True):
            if preference is not None:
                write_json(self.home / PREFERENCES, {'continuous_learning': preference})
            for path, client in paths:
                with self.subTest(path=path, client=client, preference=preference):
                    config = learning.config_for(path, hermes_home=client)
                    self.assertTrue(config['automation']['reflect'])
                    self.assertIs(config['continuous_v1'], preference is not False)
                    self.assertIs(bool(continuous_controls(config)), preference is not False)
                    if path == managed:
                        self.assertEqual(prior['fingerprint'], config['fingerprint'])
                        self.assertEqual(_scope_hash(prior), _scope_hash(config))

    def test_existing_managed_enrollment_keeps_prior_mutation_permissions(self):
        from scripts.learning_automation import options
        from scripts.learning_defaults import PREFERENCES, RECORD, enroll_native_scope

        enroll_native_scope(self.project, 'codex', 'test-model')
        config = learning.config_for(self.project)
        self.assertEqual(1, config['automation']['periodic_review']['interval_days'])
        write_json(self.home / PREFERENCES, {'ab_before_apply': True})
        config = learning.config_for(self.project)
        self.assertEqual(7, config['automation']['periodic_review']['interval_days'])
        self.assertEqual(10, config['automation']['periodic_review']['max_skills_per_batch'])
        self.assertEqual(90, options(config['automation'], 'continuous_learning')['archive_unused_after_days'])

        marker = config['state'] / RECORD
        legacy = json.loads(marker.read_text())
        self.assertIs(legacy.pop('continuous_mutations_v1'), True)
        write_json(marker, legacy)
        write_json(self.home / PREFERENCES, {'ab_before_apply': False, 'continuous_learning': True})
        enroll_native_scope(self.project, 'codex', 'test-model')
        self.assertEqual(legacy, json.loads(marker.read_text()))
        config = learning.config_for(self.project)
        self.assertTrue(config['continuous_v1'])
        self.assertEqual(7, config['automation']['periodic_review']['interval_days'])
        controls = options(config['automation'], 'continuous_learning')
        self.assertIsNone(controls['archive_unused_after_days'])
        for key in ('rollback_on_regression', 'merge_covered_skills', 'optimize_description'):
            self.assertIs(controls[key], False)

    def test_managed_archive_protection_does_not_change_journal_identity(self):
        from scripts.learning_defaults import PREFERENCES, enroll_native_scope

        self.make_skill(self.project, 'project-skill')
        enroll_native_scope(self.project, 'codex', 'test-model')
        before = learning.config_for(self.project)
        preferences = self.home / PREFERENCES
        for protected in (True, False):
            with self.subTest(protected=protected):
                write_json(preferences, {'skills': {'project-skill': {'protect_from_archive': protected}}})
                config = learning.config_for(self.project)
                self.assertEqual(before['fingerprint'], config['fingerprint'])
                self.assertTrue(config['automation']['improve'])
                self.assertIs(protected, config['skills']['project-skill']['protect_from_archive'])
        write_json(preferences, {'skills': {'project-skill': {'protect_from_archive': 1}}})
        with self.assertRaisesRegex(ValueError, 'protect_from_archive must be boolean'):
            learning.config_for(self.project)

    def scheduled_home(self):
        from scripts import learning_scheduler as scheduler

        self.configure(self.home, scope='home', selection='all', automation={
            'create': True, 'reflect': True, 'harnesses': {'codex': {'model': 'test-model'}},
            'scheduler': {'idle_minutes': 1}})
        self.enable(self.home)
        config = learning.config_for(self.home)
        with learning.connection(config) as db:
            scheduler.record_live_stop(db)
        with scheduler.registry.edit() as entries:
            entries.pop(scheduler.registry.key(scheduler.registry.scope(config)))
        return config

    def test_native_home_repair_preserves_idle_time_and_needs_no_lesson(self):
        from scripts import learning_scheduler as scheduler

        clock = self.enterContext(patch.object(scheduler.time, 'time', return_value=1800000000))
        self.enterContext(patch.object(scheduler, '_launchagent_active', return_value=True))
        self.enterContext(patch.object(scheduler, 'ensure_fallback', return_value=False))
        wake = self.enterContext(patch.object(learning, 'wake', return_value=object()))
        config = self.scheduled_home()
        self.configure(self.project, selection='all')
        self.enable(self.project)
        status = scheduler.status(config)
        self.assertEqual('not_registered', status['reason'])
        self.assertEqual([], scheduler.tick(dry_run=True)['scopes'])
        files = [config['state'] / name for name in ('enabled', 'journal.sqlite')]
        original = [p.read_bytes() for p in files]
        clock.return_value += 59
        learning.native_inventory(self.project, 'codex', include_home=True)
        for role in ('user', 'assistant'):
            learning.observe(self.project, 'codex', 'test', '1', role, 'fixture', [], arm_on_completion=True)
        self.assertEqual(1, len(scheduler.registry.read()))
        record, = scheduler.registry.read().values()
        self.assertEqual('home', record['journal_kind'])
        self.assertIn('Home', status['recovery'])
        self.assertEqual('idle_wait', scheduler.tick(dry_run=True)['scopes'][0]['reason'])
        clock.return_value += 1
        learning.native_inventory(self.project, 'codex', include_home=True)
        self.assertEqual([record], list(scheduler.registry.read().values()))
        self.assertEqual('would_start', scheduler.tick(dry_run=True)['scopes'][0]['reason'])
        self.assertEqual(original, [p.read_bytes() for p in files])
        self.assertEqual('started', scheduler.tick()['scopes'][0]['reason'])
        wake.assert_called_once_with(config, scheduler=True)

    def test_native_home_repair_rearms_standard_timer_without_writing_activity(self):
        from scripts import learning_scheduler as scheduler
        from scripts.learning_defaults import PREFERENCES, RECORD

        write_json(self.home / PREFERENCES, {'permissions': {'publication': False}})
        learning.native_inventory(self.home, 'opencode', 'provider/model')
        config = learning.config_for(self.home)
        with learning.connection(config):
            pass
        with scheduler.registry.edit() as entries:
            entries.clear()
        marker = config['state'] / RECORD
        original = marker.read_bytes()
        self.enterContext(patch.object(scheduler, '_launchagent_active', return_value=False))
        self.enterContext(patch.object(scheduler, 'ensure_fallback', return_value=False))
        self.enterContext(patch('scripts.learning_agent_lifecycle.scheduler_mode', return_value='standard'))
        with patch.object(scheduler, '_start_idle_timer') as timer:
            learning.native_inventory(self.project, 'opencode', 'provider/model')
            self.assertFalse(scheduler.status(config)['registered'])
            timer.assert_not_called()
            for _ in range(2):
                learning.native_inventory(self.home, 'opencode', 'provider/model')
                timer.assert_called_once()
                self.assertEqual(self.home, timer.call_args.args[0]['root'])
                timer.reset_mock()  # A new activation after the previous timer exited.
        self.assertEqual(original, marker.read_bytes())
        status = scheduler.status(config)
        self.assertTrue(status['registered'])
        self.assertIsNone(status['last_activity_at'])

    def test_optional_home_repair_requires_current_shared_approval(self):
        from scripts import learning_scheduler as scheduler
        from scripts.learning_defaults import PREFERENCES

        config = self.scheduled_home()
        self.configure(self.project, selection='all')
        self.enable(self.project)
        marker = config['state'] / 'enabled'
        prefs = self.home / PREFERENCES
        timer = self.enterContext(patch.object(scheduler, '_start_idle_timer'))
        for case in ('disabled', 'withdrawn', 'mismatched', 'unavailable'):
            with self.subTest(case=case):
                if case == 'disabled':
                    write_json(prefs, {'continuous_learning': False})
                elif case == 'withdrawn':
                    prefs.unlink()
                    marker.unlink()
                elif case == 'mismatched':
                    marker.write_text('0' * 64)
                else:
                    marker.unlink()
                    marker.mkdir()
                self.assertEqual(str(self.project),
                                 learning.native_inventory(self.project, 'codex', include_home=True)['root'])
                self.assertFalse(scheduler.registry.read())
                self.assertEqual('policy_unavailable_or_disabled',
                                 scheduler.status(learning.config_for(self.home))['reason'])
                timer.assert_not_called()

    def test_native_home_repair_rechecks_approval_after_waiting_for_registry(self):
        from scripts import learning_scheduler as scheduler

        config = self.scheduled_home()
        self.configure(self.project, selection='all')
        self.enable(self.project)
        current = scheduler.registry.edit

        @contextmanager
        def withdraw(**kwargs):
            with current(**kwargs) as entries:
                (config['state'] / 'enabled').unlink()
                yield entries

        with patch.object(scheduler.registry, 'edit', withdraw):
            learning.native_inventory(self.project, 'codex', include_home=True)
        self.assertFalse((config['state'] / 'enabled').exists())
        self.assertFalse(scheduler.registry.read())

    def test_native_home_repair_preserves_retry_after_losing_only_the_entry(self):
        from scripts import learning_scheduler as scheduler

        clock = self.enterContext(patch.object(scheduler.time, 'time', return_value=1800000000))
        self.enterContext(patch.object(scheduler, '_launchagent_active', return_value=True))
        self.enterContext(patch.object(scheduler, 'ensure_fallback', return_value=False))
        config = self.scheduled_home()
        self.configure(self.project, selection='all')
        self.enable(self.project)
        scheduler.register(config)
        clock.return_value += 120

        def lose_entry():
            path = scheduler.registry.directory() / 'registry.json'
            data = json.loads(path.read_text())
            data['scopes'].pop(scheduler.registry.key(scheduler.registry.scope(config)))
            path.write_text(json.dumps(data))
            learning.native_inventory(self.project, 'codex', include_home=True)

        for delay in (60, 120):
            scheduler.record_worker(config, {'status': 'service_unavailable'})
            lose_entry()
            clock.return_value += delay - 1
            self.assertEqual('retry_wait', scheduler.tick(dry_run=True)['scopes'][0]['reason'])
            clock.return_value += 1
            self.assertEqual('would_start', scheduler.tick(dry_run=True)['scopes'][0]['reason'])
        scheduler.record_worker(config, {'status': 'done', 'resources': {
            'phases': {'reflection': {'runner_attempts': 1}}}})
        lose_entry()
        self.assertIsNone(scheduler.status(config)['retry_at'])

    def test_home_repair_checks_the_enrolled_profile_even_without_a_codex_model(self):
        from scripts import learning_scheduler as scheduler
        from scripts.learning_defaults import PREFERENCES, enroll_native_scope

        write_json(self.home / PREFERENCES, {'permissions': {'publication': False}})
        original, other = self.home / 'codex-a', self.home / 'codex-b'
        original.mkdir(mode=0o700)
        other.mkdir(mode=0o700)
        enroll_native_scope(self.home, 'opencode', 'provider/model')
        enroll_native_scope(self.home, 'codex', codex_home=original)
        config = learning.config_for(self.home)
        with scheduler.registry.edit() as entries:
            entries.clear()
        self.configure(self.project, selection='all')
        self.enable(self.project)

        def activate(profile):
            learning.native_inventory(self.project, 'codex', include_home=True, codex_home=profile)
            return scheduler.status(config)['registered']

        self.assertFalse(activate(other))
        current = scheduler.registry.edit

        @contextmanager
        def switch_profile(**kwargs):
            from scripts.learning_defaults import RECORD

            with current(**kwargs) as entries:
                marker = config['state'] / RECORD
                record = json.loads(marker.read_text())
                write_json(marker, {**record, 'codex_profile': str(other)})
                yield entries

        with patch.object(scheduler.registry, 'edit', switch_profile):
            self.assertFalse(activate(original))
        self.assertTrue(activate(other))

    def test_native_default_scopes_cover_home_git_and_markerless_projects(self):
        from scripts.learning_defaults import RECORD, enroll_native_scope
        from scripts.learning_editable import DEFAULT_EDITABLE

        self.make_skill(self.home, 'home-skill')
        self.make_skill(self.project, 'project-skill')
        self.assertIsNone(learning.config_for(self.home))
        self.assertIsNone(learning.config_for(self.project))
        self.assertEqual(enroll_native_scope(self.home, 'codex'), self.home)
        self.assertEqual(enroll_native_scope(self.project, 'codex', 'test-model'), self.project)
        home, project = (learning.config_for(root) for root in (self.home, self.project))
        self.assertNotEqual(home['state'], project['state'])
        self.assertFalse((self.project / learning.CONFIG).exists())
        self.assertFalse((self.home / learning.CONFIG).exists())
        for config, name, scope in ((home, 'home-skill', 'home'), (project, 'project-skill', 'project')):
            self.assertTrue(config['managed_defaults'])
            self.assertEqual(config['automation']['max_candidates_per_batch'], 10)
            self.assertEqual(config['scope'], scope)
            self.assertEqual(config['selection'], 'all')
            self.assertEqual(list(config['skills']), [name])
            self.assertEqual(config['skills'][name]['editable'], DEFAULT_EDITABLE)
            self.assertTrue(all(config['automation'][flag] for flag in ('create', 'improve', 'reflect', 'auto_apply')))
            self.assertFalse(config['automation']['ab_before_apply'])
            self.assertEqual(config['automation']['periodic_review']['mode'], 'improve')
        marker = project['state'] / RECORD
        snapshot = marker.read_bytes(), marker.stat().st_mtime_ns
        enroll_native_scope(self.project, 'codex', 'test-model')
        self.assertEqual((marker.read_bytes(), marker.stat().st_mtime_ns), snapshot)
        self.make_skill(self.project, 'discovered-later')
        self.assertIn('discovered-later', learning.config_for(self.project)['skills'])
        checkout = self.home / 'checkout'
        subdir = checkout / 'nested'
        subdir.mkdir(parents=True)
        (checkout / '.git').write_text('gitdir: /worktrees/checkout\n')
        (subdir / 'AGENTS.md').write_text('Instructions for this subtree.\n')
        self.assertEqual(enroll_native_scope(subdir, 'codex'), checkout)
        self.assertEqual(learning.config_for(subdir)['root'], checkout)

    def test_native_codex_profile_repairs_managed_enrollment_and_authenticates_the_worker(self):
        from shutil import rmtree
        from scripts.codex_runner import _isolated_home
        from scripts.learning_worker import approved_runner

        profile = self.home / '.codex'
        profile.mkdir(mode=0o700)
        (profile / 'auth.json').write_text('{"fixture":true}', encoding='utf-8')
        (profile / 'config.toml').write_text('fixture = true', encoding='utf-8')
        learning.native_inventory(self.project, 'codex', 'test-model')
        learning.native_inventory(self.project, 'codex', 'test-model', codex_home=profile, include_home=True)
        for root in (self.project, self.home):
            config = learning.config_for(root)
            settings = config['automation']['harnesses']['codex']
            self.assertEqual(settings['codex_home'], str(profile))
            self.assertFalse(config['automation']['ab_before_apply'])
            self.assertFalse((root / learning.CONFIG).exists())
            with patch.dict('os.environ', {}, clear=True), approved_runner(config, 'codex', settings):
                temporary, isolated = _isolated_home()
                self.addCleanup(rmtree, temporary)
                self.assertEqual([path.name for path in isolated.iterdir()], ['auth.json'])
                self.assertEqual((isolated / 'auth.json').read_bytes(), (profile / 'auth.json').read_bytes())

        other = self.home / 'other-profile'
        other.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, 'another Codex profile'):
            learning.native_inventory(self.project, 'codex', 'test-model', codex_home=other)
        self.assertEqual(learning.config_for(self.project)['automation']['harnesses']['codex']['codex_home'],
                         str(profile))

    def test_managed_codex_worker_preserves_explicit_credential_sources(self):
        from scripts.learning_worker import approved_runner

        profile = self.home / '.codex'
        settings = {'codex_home': str(profile)}
        for key in ('SKILLCRAFT_CODEX_HOME', 'CODEX_API_KEY'):
            with self.subTest(key=key), patch.dict('os.environ', {key: 'explicit-fixture'}, clear=True):
                with approved_runner({'managed_defaults': True}, 'codex', settings):
                    self.assertEqual(os.environ.get(key), 'explicit-fixture')
                    self.assertNotEqual(os.environ.get('SKILLCRAFT_CODEX_HOME'), str(profile))

    def test_authored_configuration_and_revocation_take_precedence_over_managed_defaults(self):
        from scripts.learning_defaults import PREFERENCES, RECORD, enroll_native_scope

        config_path = self.project / learning.CONFIG
        self.configure(self.project, selection='all', enabled=False)
        prior = config_path.read_bytes()
        enroll_native_scope(self.project, 'codex', 'test-model')
        self.assertIsNone(learning.config_for(self.project))
        self.assertEqual(config_path.read_bytes(), prior)
        self.assertFalse((learning.learning_state(self.project) / RECORD).exists())
        self.configure(self.project, selection='all')
        self.enable(self.project)
        marker = learning.learning_state(self.project) / 'enabled'
        marker.unlink()
        enroll_native_scope(self.project, 'codex', 'test-model')
        self.assertIsNone(learning.config_for(self.project))
        self.assertFalse(marker.exists())
        self.assertFalse((marker.parent / RECORD).exists())
        config_path.unlink()
        write_json(self.home / PREFERENCES, {'enabled': False})
        enroll_native_scope(self.project, 'codex', 'test-model')
        self.assertIsNone(learning.config_for(self.project))
        self.assertFalse((marker.parent / RECORD).exists())

    def test_capture_only_registration_is_protected_without_a_timer(self):
        from scripts import learning_scheduler_registry as registry

        self.configure(self.project, selection='all')
        self.enable(self.project)
        self.assertFalse(registry.read())
        config = learning.config_for(self.project)
        self.assertTrue(learning.observe(self.project, 'codex', 's', 'one', 'user', 'first', []))
        original = (config['state'] / 'journal.sqlite').read_bytes()
        self.project.rename(self.home / 'away')
        self.configure(self.project, selection='all')
        with self.assertRaisesRegex(ValueError, 'confirm-project'):
            learning.observe(self.project, 'codex', 's', 'two', 'user', 'second', [])
        self.assertEqual((config['state'] / 'journal.sqlite').read_bytes(), original)
        registry.confirm_project(self.project)
        self.assertEqual(learning.config_for(self.project)['state'], config['state'])
        self.assertFalse(registry.read())

    def test_confirmed_child_runs_without_recovering_unconfirmed_parent(self):
        from scripts import learning_scheduler_registry as registry

        child = self.project / 'child'
        for root in (self.project, child):
            self.configure(root, selection='all')
            self.enable(root)
        (registry.directory() / 'registry.json').unlink()
        registry.confirm_project(child)
        parent = learning.learning_state(self.project)
        with redirect_stdout(io.StringIO()), patch.object(learning, 'wake') as wake:
            for pending in (False, True):
                if pending:
                    (parent / 'linked-pending.json').write_text('{}')
                for command in ('inventory', 'native-inventory', 'work'):
                    with self.subTest(pending=pending, command=command):
                        extra = ['codex'] if command == 'native-inventory' else []
                        self.assertEqual(learning.main([command, str(child), *extra]), 0)
            wake.assert_not_called()
        with self.assertRaises(registry.ProjectChanged):
            learning.config_for(self.project)
        self.assertEqual((parent / 'linked-pending.json').read_text(), '{}')

    def test_new_profile_cannot_adopt_an_unconfirmed_shared_enrollment(self):
        from scripts import learning_scheduler_registry as registry

        self.configure(self.project, selection='all')
        self.enable(self.project)
        (registry.directory() / 'registry.json').unlink()
        profile = self.home / 'hermes'
        profile.mkdir()
        with self.assertRaises(registry.ProjectChanged):
            learning.config_for(self.project, enrolling=True, hermes_home=profile)
        registry.confirm_project(self.project)
        self.assertIsNotNone(learning.config_for(self.project, enrolling=True, hermes_home=profile))

    def test_enabling_shared_learning_does_not_confirm_a_legacy_hermes_only_journal(self):
        from scripts import learning_scheduler_registry as registry

        self.configure(self.project, selection='all')
        profile = self.home / 'hermes'
        profile.mkdir()
        self.enable(self.project, '--hermes-home', str(profile))
        (registry.directory() / 'registry.json').unlink()
        self.project.rename(self.home / 'away')
        self.configure(self.project, selection='all')
        self.enable(self.project)
        with self.assertRaises(registry.ProjectChanged):
            learning.config_for(self.project, hermes_home=profile)
        registry.confirm_project(self.project, profile)
        self.assertFalse(learning.config_for(self.project, hermes_home=profile)['auto_import'])

    def test_first_managed_hermes_journal_after_shared_confirmation_is_bound(self):
        from scripts import learning_scheduler_registry as registry

        profile = self.home / 'hermes'
        profile.mkdir()
        learning.native_inventory(self.project, 'hermes', hermes_home=profile)
        (registry.directory() / 'registry.json').unlink()
        registry.confirm_project(self.project)
        learning.native_inventory(self.project, 'hermes', hermes_home=profile)
        with learning.connection(learning.config_for(self.project, hermes_home=profile)):
            pass
        self.assertIsNotNone(learning.config_for(self.project, hermes_home=profile))

    def test_project_copy_needs_confirmation_before_native_capture_or_enrollment(self):
        from scripts.learning_defaults import RECORD

        learning.native_inventory(self.project, 'codex', 'test-model')
        config = learning.config_for(self.project)
        state = config['state']
        marker = (state / RECORD).read_bytes()

        def capture(turn):
            return learning.observe(self.project, 'codex', 'session', turn, 'user', 'example', [])

        self.assertTrue(capture('before'))
        original = (state / 'journal.sqlite').read_bytes()
        self.project.rename(self.home / 'away')
        self.project.mkdir()
        with self.assertRaisesRegex(ValueError, 'confirm-project'):
            learning.native_inventory(self.project, 'opencode', 'provider/test-model')
        with self.assertRaisesRegex(ValueError, 'confirm-project'):
            capture('after')
        with self.assertRaisesRegex(ValueError, 'confirm-project'):
            with learning.connection(config):
                self.fail('accepted a stale scope')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(0, learning.main(['confirm-project', str(self.project)]))
        self.assertEqual((state / RECORD).read_bytes(), marker)
        self.assertEqual((state / 'journal.sqlite').read_bytes(), original)
        self.assertTrue(capture('after'))
        self.assertFalse(capture('after'))
        with learning.connection(learning.config_for(self.project)) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT turn FROM messages ORDER BY seq')], ['before', 'after'])

    def test_managed_preferences_exclude_exact_ids_and_can_enable_ab(self):
        from scripts.learning_defaults import PREFERENCES, enroll_native_scope

        self.make_skill(self.project, 'demo')
        self.make_skill(self.project, 'demo-other')
        enroll_native_scope(self.project, 'codex', 'test-model')
        before = learning.config_for(self.project)
        self.assertEqual(set(before['skills']), {'demo', 'demo-other'})
        write_json(self.home / PREFERENCES, {'exclude': ['demo'], 'ab_before_apply': True})
        after = learning.config_for(self.project)
        self.assertNotEqual(after['fingerprint'], before['fingerprint'])
        self.assertEqual(list(after['skills']), ['demo-other'])
        self.assertTrue(after['automation']['ab_before_apply'])
        self.assertEqual(after['automation']['cases'], {})

    def test_owner_exclusion_applies_to_existing_explicit_enrollment_without_reapproval(self):
        from scripts.learning_defaults import PREFERENCES

        source = self.make_skill(self.project)
        self.configure(self.project, skills={'demo': {'source': source.relative_to(self.project).as_posix()}})
        self.enable(self.project)
        before = learning.config_for(self.project)
        marker = before['state'] / 'enabled'
        prior = marker.read_bytes(), marker.stat().st_mtime_ns
        write_json(self.home / PREFERENCES, {'exclude': ['demo']})
        blocked = learning.config_for(self.project)
        self.assertEqual(blocked['excluded_skills'], ['demo'])
        self.assertNotEqual(blocked['fingerprint'], before['fingerprint'])
        self.assertEqual(blocked['authored_fingerprint'], before['fingerprint'])
        self.assertEqual(blocked['skills'], {})
        self.assertEqual((marker.read_bytes(), marker.stat().st_mtime_ns), prior)

    def test_completed_turn_with_an_excluded_skill_discards_pending_material(self):
        from scripts.learning_defaults import PREFERENCES

        skip = self.make_skill(self.project, 'skip')
        included = self.make_skill(self.project, 'include')
        learning.native_inventory(self.project, 'codex', 'test-model')
        write_json(self.home / PREFERENCES, {'exclude': ['skip']})
        config = learning.config_for(self.project)
        inventory = learning.source_inventory(config)
        self.assertEqual({entry['path'] for entry in inventory},
                         {str(skip / 'SKILL.md'), str(included / 'SKILL.md')})
        with patch.object(learning, 'wake') as wake:
            self.assertTrue(learning.observe(self.project, 'codex', 'session', 'mixed',
                                             'user', 'Private instruction.', [], defer_feedback=True))
            self.assertFalse(learning.observe(self.project, 'codex', 'session', 'mixed',
                                              'assistant', 'Private result.', inventory))
            wake.assert_not_called()
            with learning.connection(config) as db:
                for table in ('messages', 'observations', 'pending_feedback', 'artifact_turn_snapshots'):
                    self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)
            self.assertTrue(learning.observe(self.project, 'codex', 'session', 'allowed', 'user', 'Request.', []))
            self.assertTrue(learning.observe(self.project, 'codex', 'session', 'allowed', 'assistant', 'Result.',
                                             [v for v in inventory if v['path'] == str(included / 'SKILL.md')]))
        with learning.connection(config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 2)

    def test_capture_only_exclusion_discards_pending_turn_without_starting_automation(self):
        from scripts.learning_scheduler import _message_seq

        skip = self.make_skill(self.project, 'skip')
        self.make_skill(self.project, 'include')
        self.configure(self.project, selection='all', exclude=['skip'])
        self.enable(self.project)
        config = learning.config_for(self.project)
        inventory = learning.source_inventory(config)
        excluded = [r for r in inventory if r['path'] == str(skip / 'SKILL.md')]
        included = [r for r in inventory if r not in excluded]
        self.assertEqual((len(excluded), len(included)), (1, 1))
        for harness in ('codex', 'opencode'):
            with self.subTest(harness=harness), patch.object(learning, 'wake') as wake:
                scope = self.project, harness, 'session'
                self.assertTrue(learning.observe(*scope, 'shown', 'user', 'Request.', []))
                self.assertTrue(learning.observe(*scope, 'shown', 'assistant', 'Result.', included))
                self.assertTrue(learning.observe(*scope, 'hidden', 'user', 'Incorrect.', [],
                                                 target_turn='shown', defer_feedback=True))
                with learning.connection(config) as db:
                    seq = _message_seq(db)
                    self.assertTrue(db.execute('SELECT 1 FROM pending_feedback').fetchone())
                for turn in ('hidden', 'hidden', 'shown'):
                    receipt = {}
                    self.assertFalse(learning.observe(*scope, turn, 'assistant', 'Private.', excluded,
                                                      receipt=receipt))
                    self.assertEqual(receipt, {'status': 'rejected', 'reason': 'excluded'})
                with learning.connection(config) as db:
                    self.assertEqual(_message_seq(db), seq)
                    self.assertFalse(db.execute('SELECT 1 FROM pending_feedback').fetchone())
                    rows = db.execute('SELECT turn,role FROM messages WHERE harness=? ORDER BY seq', (harness,))
                    self.assertEqual([tuple(r) for r in rows], [('shown', 'user'), ('shown', 'assistant')])
                    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    self.assertFalse(tables & {'artifact_turn_snapshots', 'task_checks', 'artifact_inspection_windows'})
                self.assertIsNone(learning.config_for(self.project).get('automation'))
                self.assertFalse((config['state'] / 'artifact-windows.sqlite').exists())
                wake.assert_not_called()

    def test_capture_only_exclusion_cleans_existing_artifacts_for_just_one_turn(self):
        from scripts.learning_observations import SCHEMA

        self.make_skill(self.project, 'skip')
        self.configure(self.project, selection='all', exclude=['skip'])
        self.enable(self.project)
        config = learning.config_for(self.project)
        scope = self.project, 'codex', 'session'
        self.assertTrue(learning.observe(*scope, 'hidden', 'user', 'Request.', []))
        with learning.connection(config) as db:
            db.executescript(SCHEMA)
            for turn in ('hidden', 'other'):
                key = ('codex', 'session', turn)
                db.execute("INSERT INTO artifact_turn_snapshots VALUES (?,?,?,'s','c','d','{}','f')", key)
                db.execute("INSERT INTO task_checks VALUES (?,?,?,'p','{}','watching',NULL)", key)
                db.execute("INSERT INTO artifact_inspection_windows VALUES (?,?,?,'f','[]')", key)
        self.assertFalse(learning.observe(*scope, 'hidden', 'assistant', 'Private.',
                                          learning.source_inventory(config)))
        with learning.connection(config) as db:
            self.assertFalse(db.execute('SELECT 1 FROM messages').fetchone())
            for table in ('artifact_turn_snapshots', 'task_checks', 'artifact_inspection_windows'):
                self.assertEqual([r[0] for r in db.execute(f'SELECT turn FROM {table}')], ['other'])
        self.assertEqual(list(config['state'].glob('artifact-*')), [])

    def test_capture_only_replay_retires_window_after_ledger_contention(self):
        from scripts.learning_artifact_windows import open_window, window_transaction
        from scripts.learning_observations import _artifact_turn_key

        self.make_skill(self.project, 'skip')
        self.configure(self.project, selection='all', exclude=['skip'])
        self.enable(self.project)
        config = learning.config_for(self.project)
        excluded = learning.source_inventory(config)
        for harness in ('codex', 'opencode'):
            with self.subTest(harness=harness):
                turn = harness, 'session', 'busy'
                key = _artifact_turn_key(config, *turn)
                self.assertTrue(learning.observe(self.project, *turn, 'user', 'Request.', []))
                with window_transaction(config) as ledger:
                    self.assertTrue(open_window(ledger, key, ['item.txt'], epoch='initial'))
                with window_transaction(config) as locked:
                    self.assertIsNotNone(locked)
                    self.assertFalse(learning.observe(self.project, *turn, 'assistant', 'Private.', excluded))
                with learning.connection(config) as db:
                    self.assertFalse(db.execute('SELECT 1 FROM messages').fetchone())
                # OpenCode can replay the completion without its original read events.
                replay = [] if harness == 'opencode' else excluded
                self.assertFalse(learning.observe(self.project, *turn, 'assistant', 'Private.', replay))
                with window_transaction(config) as ledger:
                    row = ledger.execute('SELECT status FROM artifact_windows WHERE turn_key=?', (key,)).fetchone()
                    self.assertEqual(row, ('closed',))

    def test_excluded_prompt_cleanup_preserves_idle_time_across_recovery_orders(self):
        from scripts import learning_scheduler as scheduler
        from scripts.learning_defaults import PREFERENCES

        self.make_skill(self.project, 'skip')
        profile = self.home / '.hermes'
        profile.mkdir()
        learning.native_inventory(self.project, 'hermes', 'test:model', hermes_home=profile)
        write_json(self.home / PREFERENCES, {'exclude': ['skip']})
        config = learning.config_for(self.project, hermes_home=profile)
        inventory = learning.source_inventory(config)

        def recover(turn):
            # An unrelated reply without a prompt is retained as history.
            self.assertTrue(learning.observe(self.project, 'hermes', 'other', turn, 'assistant',
                                             'Unpaired reply.', [], hermes_home=profile))

        previous = 0
        with patch.object(learning, 'wake') as wake:
            for turn in ('before', 'between', 'after', 'none'):
                with self.subTest(recovery=turn):
                    if turn == 'before':
                        recover(turn)
                    self.assertTrue(learning.observe(self.project, 'hermes', 'live', turn, 'user',
                                                     'Private prompt.', [], hermes_home=profile))
                    with learning.connection(config) as db:
                        live, at, due = scheduler._idle_activity(db, config, {}, 500)
                    self.assertGreater(live, previous)
                    previous = live
                    if turn == 'between':
                        recover(turn)
                    self.assertFalse(learning.observe(self.project, 'hermes', 'live', turn, 'assistant',
                                                      'Private answer.', inventory, hermes_home=profile))
                    if turn == 'after':
                        recover(turn)
                    with learning.connection(config) as db:
                        record = {'last_message_seq': live, 'last_activity_at': at}
                        self.assertEqual(scheduler._idle_activity(db, config, record, 550), (live, at, due))
                        self.assertFalse(db.execute("SELECT 1 FROM messages WHERE session='live'").fetchone())
            wake.assert_not_called()

    def test_live_hermes_clock_survives_delayed_sync_with_or_without_profile_work(self):
        from scripts import learning_scheduler as scheduler
        from scripts.learning_automation import automatic_policy

        self.enterContext(patch.object(scheduler, '_launchagent_active', return_value=True))
        self.enterContext(patch.object(learning, 'wake', return_value=None))
        self.enterContext(patch.dict(os.environ, {'SKILLCRAFT_CAPTURE_RECEIPT': '1'}))
        clock = self.enterContext(patch.object(scheduler.time, 'time'))

        def cli(*args, payload=None):
            output = io.StringIO()
            with redirect_stdout(output), patch('sys.stdin', io.StringIO(json.dumps(payload))):
                self.assertEqual(learning.main(['--hermes-home', str(profile), *args]), 0)
            return json.loads(output.getvalue())

        for require_ab in (False, True):
            with self.subTest(require_ab=require_ab):
                clock.return_value = 1800000000
                project, profile = self.project / str(require_ab), self.home / f'profile-{require_ab}'
                project.mkdir()
                config = automatic_policy('project', 'codex', 'test-model')
                config['automation'].update(auto_apply=False, ab_before_apply=require_ab,
                                            scheduler={'idle_minutes': 1})
                write_json(project / learning.CONFIG, config)
                self.enable(project)
                cli('enable', str(project), '--auto-import')
                shared = learning.config_for(project)
                with learning.connection(shared) as db:
                    db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                               "VALUES('codex','a','first','assistant','{}')")
                scheduler.start(shared)
                clock.return_value += 65
                payload = dict(project=str(project), harness='hermes', session='session', turn='T1',
                               loaded=[], artifact_snapshot=False)
                orphan = cli('observe', payload={**payload, 'turn': 'orphan', 'role': 'assistant',
                                                 'text': 'A reply with no captured prompt.'})
                self.assertTrue(orphan['inserted'])
                self.assertFalse(scheduler.defer_worker(shared))
                local = learning.config_for(project, hermes_home=profile)
                with learning.connection(local) as db:
                    self.assertEqual(scheduler._message_seq(db), 0)
                for role in ('user', 'assistant'):
                    result = cli('observe', payload={**payload, 'role': role, 'text': f'Example {role}.'})
                    self.assertTrue(result['inserted'])
                self.assertTrue(scheduler.defer_worker(shared))
                clock.return_value += 5
                cli('sync-hermes', str(project), 'session')
                clock.return_value += 10
                result = cli('observe', payload={**payload, 'role': 'assistant', 'text': 'Example assistant.'})
                self.assertFalse(result['inserted'])
                cli('sync-hermes', str(project), 'session')
                with learning.connection(shared) as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 3)
                    self.assertEqual(scheduler._message_seq(db), 1)
                clock.return_value += 44
                self.assertTrue(scheduler.defer_worker(shared))
                clock.return_value += 1
                self.assertFalse(scheduler.defer_worker(shared))

    def test_managed_hermes_import_works_with_periodic_schema_initialization(self):
        profile = self.home / '.hermes'
        profile.mkdir()
        inventory = learning.native_inventory(self.project, 'hermes', 'test:model', hermes_home=profile)
        self.assertTrue(inventory['auto_import'])
        approvals = learning.hermes_approval_status(self.project, profile)
        self.assertEqual('managed', approvals['shared_approval']['status'])
        self.assertEqual('managed', approvals['profile_approval']['status'])
        self.assertTrue(approvals['profile_approval']['auto_import'])
        self.assertIsNone(approvals['remedial_command'])
        sibling = profile / 'profiles/other'
        sibling.mkdir(parents=True)
        other = learning.hermes_approval_status(self.project, sibling)
        self.assertEqual('inactive', other['profile_approval']['status'])
        self.assertFalse(other['profile_approval']['auto_import'])
        with patch.object(learning, 'wake'):
            for role in ('user', 'assistant'):
                self.assertTrue(learning.observe(self.project, 'hermes', 'session', 'turn', role,
                                                 'Test turn.', [], hermes_home=profile))
            learning.import_hermes(self.project, profile, completed_session='session', automatic=True)
            learning.import_hermes(self.project, profile, completed_session='session', automatic=True)
        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            self.assertEqual([row['role'] for row in db.execute('SELECT role FROM messages ORDER BY seq')],
                             ['user', 'assistant'])

    def test_native_runners_share_one_enrollment_without_losing_any_model(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        profile = self.home / '.hermes'
        profile.mkdir()
        gate = Barrier(3)
        models = {'codex': 'test-model', 'opencode': 'test/model', 'hermes': 'test:model'}

        def enroll(harness):
            gate.wait(timeout=5)
            return learning.native_inventory(self.project, harness, models[harness],
                                             hermes_home=profile if harness == 'hermes' else None)

        with ThreadPoolExecutor(max_workers=3) as pool:
            opened = list(pool.map(enroll, models))
        self.assertTrue(all(result['root'] == str(self.project) and result['managed_defaults'] for result in opened))
        config = learning.config_for(self.project)
        self.assertEqual(models, {harness: settings['model']
                                  for harness, settings in config['automation']['harnesses'].items()})
        self.assertIs(config['automation']['ab_before_apply'], False)
        self.assertTrue(learning.config_for(self.project, hermes_home=profile)['auto_import'])
        self.assertFalse((self.project / learning.CONFIG).exists())

    def test_empty_automatic_scope_accepts_new_skills_without_reenrollment(self):
        self.configure(self.project, selection='all')
        self.enable(self.project)
        initial = learning.config_for(self.project)
        self.assertEqual(initial['skills'], {})
        self.make_skill(self.project)
        current = learning.config_for(self.project)
        self.assertEqual(current['fingerprint'], initial['fingerprint'])
        self.assertEqual(set(current['skills']), {'demo'})
        loaded = learning.source_inventory(current)
        self.assertTrue(learning.observe(self.project, 'codex', 'session', 'read', 'user', 'Use demo', []))
        self.assertTrue(learning.observe(self.project, 'codex', 'session', 'read', 'assistant', 'Output', loaded))
        self.assertTrue(learning.observe(self.project, 'codex', 'session', 'feedback', 'user',
                                         'It works.', [], target_turn='read'))
        with learning.connection(current) as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT skill,kind FROM evidence')],
                             [('demo', 'success')])

    def test_incomplete_discovery_still_identifies_excluded_reads(self):
        from scripts.learning_defaults import PREFERENCES

        excluded = self.make_skill(self.project, 'skip')
        other = self.make_skill(self.project, 'other', '.hermes/skills')
        learning.native_inventory(self.project, 'codex', 'test-model')
        write_json(self.home / PREFERENCES, {'exclude': ['skip']})
        config = learning.config_for(self.project)
        loaded = [row for row in learning.source_inventory(config) if row['path'] == str(excluded / 'SKILL.md')]
        self.assertEqual(len(loaded), 1)
        self.assertTrue(learning.observe(self.project, 'codex', 'session', 'turn', 'user', 'Request.', [],
                                         defer_feedback=True))
        original = Path.iterdir

        def interrupt(directory):
            if directory == other.parent:
                raise PermissionError('Temporarily unreadable')
            return original(directory)

        with patch.object(Path, 'iterdir', interrupt), patch.object(learning, 'wake') as wake:
            current = learning.config_for(self.project)
            self.assertFalse(current['skills'])
            self.assertEqual(learning.source_inventory(current), loaded)
            self.assertFalse(learning.observe(self.project, 'codex', 'session', 'turn', 'assistant', 'Result.', loaded))
            wake.assert_not_called()
        with learning.connection(config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        self.assertEqual(set(learning.config_for(self.project)['skills']), {'other'})

    def test_excluded_receipt_survives_a_failed_manifest_read_on_completion(self):
        excluded = self.make_skill(self.project, 'skip')
        self.configure(self.project, selection='all', exclude=['skip'],
                       automation={'reflect': True, 'improve': True, 'auto_apply': False})
        self.enable(self.project)
        config = learning.config_for(self.project)
        loaded = learning.source_inventory(config)
        self.assertEqual([row['path'] for row in loaded], [str(excluded / 'SKILL.md')])
        self.assertTrue(learning.observe(self.project, 'codex', 's', 'turn', 'user', 'Prompt.', []))
        original = Path.open
        failures = []

        def interrupt(path, *args, **kwargs):
            if path == excluded / 'SKILL.md' and not failures:
                failures.append(path)
                raise PermissionError('Missing on first read')
            return original(path, *args, **kwargs)

        with patch.object(Path, 'open', interrupt), patch.object(learning, 'wake') as wake:
            self.assertFalse(learning.observe(self.project, 'codex', 's', 'turn', 'assistant', 'Answer.', loaded))
            wake.assert_not_called()
        self.assertEqual(len(failures), 1)
        with learning.connection(config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)

    def test_complete_discovery_only_rejects_the_exact_excluded_source(self):
        from scripts import learning_journal

        approved = self.home / 'approved'
        unrelated = self.make_skill(approved, 'skip', 'team')
        pinned = self.make_skill(self.project, 'skip')
        duplicate = self.make_skill(self.project, 'skip', '.codex/skills')
        managed = self.make_skill(self.project, 'skip', '.hermes/skills')
        (managed / '.git').mkdir()
        self.configure(self.project, selection='all', exclude=['skip'], linked_skill_roots=[str(approved)],
                       skills={'skip': {'source': '.agents/skills/skip'}})
        config = learning.config_for(self.project, enrolling=True)
        for source in (pinned, duplicate, managed, unrelated):
            with self.subTest(source=source):
                facts = {'journal': {'exclude_candidates': [{'path': str(source / 'SKILL.md')}]}}
                self.assertEqual(learning_journal.excluded(config, None, [], facts), source == pinned)

    def test_excluded_receipt_survives_failure_on_recheck_of_directory_or_alias(self):
        local = self.make_skill(self.project, 'skip')
        approved = self.home / 'approved'
        linked = self.make_skill(approved, 'linked', 'team')
        (local.parent / 'linked').symlink_to(linked, target_is_directory=True)
        self.configure(self.project, selection='all', exclude=['skip', 'linked'],
                       linked_skill_roots=[str(approved)],
                       automation={'reflect': True, 'improve': True, 'auto_apply': False})
        self.enable(self.project)
        config = learning.config_for(self.project)
        receipts = learning.source_inventory(config)
        self.assertEqual(len(receipts), 2)
        for source, method, failed in ((local, 'lstat', local), (linked, 'open', linked / 'SKILL.md')):
            turn = source.name
            loaded = [r for r in receipts if r['path'] == str(source / 'SKILL.md')]
            self.assertEqual(len(loaded), 1)
            self.assertTrue(learning.observe(self.project, 'codex', 's', turn, 'user', 'Prompt.', []))
            original = getattr(Path, method)
            calls = []

            def interrupt(path, *args, **kwargs):
                if path == failed:
                    calls.append(path)
                    if len(calls) == 2:
                        raise PermissionError('Missing on recheck')
                return original(path, *args, **kwargs)

            with self.subTest(source=turn), patch.object(Path, method, interrupt), patch.object(learning, 'wake') as wake:
                accepted = learning.observe(self.project, 'codex', 's', turn, 'assistant', 'Answer.', loaded)
                self.assertGreaterEqual(len(calls), 2)
                self.assertFalse(accepted)
                wake.assert_not_called()
        with learning.connection(config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)

    def test_failed_local_pin_does_not_block_an_unrelated_read_under_an_approved_root(self):
        from scripts import learning_journal

        approved = self.home / 'approved'
        unrelated = self.make_skill(approved, 'skip', 'team')
        pinned = self.make_skill(self.project, 'skip')
        self.configure(self.project, selection='all', exclude=['skip'], linked_skill_roots=[str(approved)],
                       skills={'skip': {'source': '.agents/skills/skip'}})
        original = Path.open

        def interrupt(path, *args, **kwargs):
            if path == pinned / 'SKILL.md':
                raise PermissionError('Missing on first read')
            return original(path, *args, **kwargs)

        with patch.object(Path, 'open', interrupt):
            config = learning.config_for(self.project, enrolling=True)
        for source in (pinned, unrelated):
            with self.subTest(source=source):
                facts = {'journal': {'exclude_candidates': [{'path': str(source / 'SKILL.md')}]}}
                self.assertEqual(learning_journal.excluded(config, None, [], facts), source == pinned)

    def test_disputed_exclusions_follow_the_exact_id_and_active_roots(self):
        from scripts import learning_journal

        profile = self.home / 'profiles/work'
        first = self.make_skill(self.home, 'skip')
        second = self.make_skill(profile, 'skip', 'skills/team')
        self.configure(self.home, scope='home', selection='all', exclude=['skip'],
                       linked_skill_roots=[str(self.home / 'approved')])
        original = Path.iterdir

        def interrupt(path):
            if path in (first.parent, second.parent):
                raise PermissionError('Missing on completion')
            return original(path)

        with patch.object(Path, 'iterdir', interrupt):
            config = learning.config_for(self.home, enrolling=True, hermes_home=profile)
        for path, denied in (
                ('.agents/skills/skip/SKILL.md', True),
                ('profiles/work/skills/team/skip/SKILL.md', True),
                ('profiles/work/skills/other/skip/SKILL.md', False),
                ('.codex/skills/skip/SKILL.md', False),
                ('approved/team/skip/SKILL.md', True),
                ('.hermes/skills/skip/SKILL.md', False),
                ('profiles/work/skills/a/b/skip/SKILL.md', False),
                ('.agents/skills/other/SKILL.md', False),
                ('other/skip/SKILL.md', False),
                ('approved-team/skip/SKILL.md', False),
                ('approved/team/skip/README.md', False)):
            with self.subTest(path=path):
                facts = {'journal': {'exclude_candidates': [{'path': str(self.home / path)}]}}
                self.assertEqual(learning_journal.excluded(config, None, [], facts), denied)
        self.assertFalse(config['skills'])

    def test_incomplete_root_preserves_curator_inventory_and_pin(self):
        from scripts import learning_curator

        source = self.make_skill(self.project)
        other = self.make_skill(self.project, directory='.hermes/skills')
        self.configure(self.project, selection='all', skills={'demo': {'source': '.agents/skills/demo'}})
        self.enable(self.project)
        original = Path.iterdir

        def interrupt(directory):
            if directory == other.parent:
                raise PermissionError('Temporarily unreadable')
            return original(directory)

        with patch.object(Path, 'iterdir', interrupt):
            inventory = learning_curator.report(root=self.project)['inventory']
        self.assertEqual([(entry['source'], entry['selected_for_learning']) for entry in inventory],
                         [(source.relative_to(self.project).as_posix(), True)])

    def test_exclusion_applies_to_later_skills_and_source_pin_resolves_collisions(self):
        self.configure(self.project, selection='all', exclude=['skip'],
                       skills={'demo': {'source': './.codex/skills/demo'}})
        self.enable(self.project)
        self.make_skill(self.project)
        self.make_skill(self.project, directory='.codex/skills')
        self.make_skill(self.project, 'skip')
        self.make_skill(self.project, 'ambiguous')
        self.make_skill(self.project, 'ambiguous', '.codex/skills')
        self.make_skill(self.project, 'included')
        config = learning.config_for(self.project)
        self.assertEqual(set(config['skills']), {'demo', 'included'})
        self.assertEqual(config['skills']['demo']['source'], '.codex/skills/demo')
        path = self.project / '.codex/skills/demo'
        path.rename(path.with_name('moved'))
        path.symlink_to(self.project / '.agents/skills/demo', target_is_directory=True)
        self.assertEqual(set(learning.config_for(self.project)['skills']), {'included'})

    def test_linked_skill_added_after_enable_records_canonical_version_without_auto_apply(self):
        checkout = self.root / 'shared-checkout'
        skill = self.make_skill(checkout, directory='skills/team')
        (checkout / '.git').mkdir()
        self.configure(self.project, selection='all', linked_skill_roots=[str(skill.parent)],
                       defaults={'auto_apply': True})
        self.enable(self.project)
        config = learning.config_for(self.project)
        self.assertFalse(config['skills'])

        link = self.project / '.hermes/skills/demo'
        link.parent.mkdir(parents=True)
        link.symlink_to(skill, target_is_directory=True)
        second_link = self.project / '.agents/skills/demo'
        second_link.parent.mkdir(parents=True)
        second_link.symlink_to(skill, target_is_directory=True)
        config = learning.config_for(self.project)
        settings = config['skills']['demo']
        self.assertEqual(learning.skill_source(config, settings), skill)
        self.assertIs(settings['auto_apply'], False)
        loaded = learning.source_inventory(config)
        self.assertEqual([entry['path'] for entry in loaded], [str(skill / 'SKILL.md')])
        version = loaded[0]['snapshot_hash']
        loaded[0]['path'] = str(link / 'SKILL.md')
        self.assertTrue(learning.observe(self.project, 'codex', 'session', 'read', 'user', 'Use demo', []))
        self.assertTrue(learning.observe(self.project, 'codex', 'session', 'read', 'assistant', 'Output', loaded))
        self.assertTrue(learning.observe(self.project, 'codex', 'session', 'confirm', 'user',
                                         'I verified it works.', [], target_turn='read'))
        with learning.connection(config) as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT skill, version, kind FROM evidence')],
                             [('demo', version, 'success')])
        self.assertEqual(learning.tree_hash(skill), version)

    def test_link_retarget_requires_approval_for_new_source_even_with_identical_contents(self):
        first = self.make_skill(self.root / 'first')
        second = self.make_skill(self.root / 'second')
        link = self.project / '.agents/skills/demo'
        link.parent.mkdir(parents=True)
        link.symlink_to(first, target_is_directory=True)
        self.configure(self.project, selection='all', linked_skill_roots=[str(first.parent), str(second.parent)],
                       defaults={'train': 'train.json', 'holdout': 'holdout.json'})
        for split in ('train', 'holdout'):
            write_json(self.project / f'{split}.json', {
                'evals': [{'id': split, 'prompt': f'Use demo for {split}', 'expectations': []}],
            })
        self.enable(self.project)
        prior = learning.config_for(self.project)
        approved = learning.require_model_approval(prior, name='demo')
        self.assertTrue(learning.approval_still_current(prior, approved, name='demo'))

        link.unlink()
        link.symlink_to(second, target_is_directory=True)
        self.assertEqual(learning.tree_hash(first), learning.tree_hash(second))
        self.assertEqual(learning.source_inventory(prior), [])
        current = learning.config_for(self.project)
        self.assertEqual(learning.skill_source(current, current['skills']['demo']), second)
        self.assertFalse(learning.approval_still_current(current, approved, name='demo'))
        with self.assertRaisesRegex(ValueError, 'source changed'):
            learning.require_model_approval(current, name='demo')

    def test_home_journal_stays_separate_from_project_and_repository_sessions(self):
        self.configure(self.home, scope='home', selection='all')
        self.make_skill(self.home, 'global-skill')
        self.enable(self.home)
        local_chat = self.home / 'scratch' / 'chat'
        local_chat.mkdir(parents=True)
        home = learning.config_for(local_chat)
        self.assertEqual(home['root'], self.home)
        self.assertEqual(set(home['skills']), {'global-skill'})
        mounted = self.home / 'mounted-workspace'
        mounted.mkdir()
        with patch.object(Path, 'is_mount', lambda path: path == mounted):
            self.assertIsNone(learning.config_for(mounted))
        repo = self.home / 'repo'
        repo.mkdir()
        (repo / '.git').write_text('gitdir: /worktrees/repo\n')
        self.assertIsNone(learning.config_for(repo))
        (self.project / 'AGENTS.md').touch()
        self.assertIsNone(learning.config_for(self.project))
        self.configure(self.project, selection='all')
        self.make_skill(self.project, 'project-skill')
        self.enable(self.project)
        project = learning.config_for(self.project)
        self.assertNotEqual(project['state'], home['state'])
        self.assertEqual(set(project['skills']), {'project-skill'})
        self.configure(self.project, selection='all', enabled=False)
        self.assertIsNone(learning.config_for(self.project))

    def test_activity_enrollment_preserves_history_and_isolates_home(self):
        automation = {'reflect': True, 'create': True, 'harnesses': {'codex': {'model': 'gpt-test'}}}
        self.configure(self.home, scope='home', selection='all', sources=['sessions', 'evals'])
        self.enable(self.home)
        chat = self.home / 'scratch'
        chat.mkdir()
        with patch.object(learning, 'wake') as wake, patch('scripts.learning_batch.due', return_value=False):
            self.assertTrue(learning.observe(chat, 'codex', 's', 'old', 'user', 'Old request', []))
            self.assertTrue(learning.observe(chat, 'codex', 's', 'old', 'assistant', 'Old answer', []))
            self.configure(self.home, scope='home', selection='all', sources=['sessions', 'evals'],
                           automation=automation)
            self.enable(self.home)
            self.configure(self.project, selection='all', sources=['sessions', 'evals'], automation=automation)
            self.enable(self.project)

            self.assertFalse(learning.observe(chat, 'codex', 's', 'old', 'assistant', 'Old answer', []))
            for root in (chat, self.project):
                self.assertTrue(learning.observe(root, 'codex', 's', 'new', 'user', 'New request', []))
                self.assertTrue(learning.observe(root, 'codex', 's', 'new', 'assistant', 'New answer', []))

        for root, message_count in ((chat, 4), (self.project, 2)):
            config = learning.config_for(root)
            with learning.connection(config) as db:
                self.assertEqual({'messages': 2, 'completed_turns': 1, 'tool_calls': 0},
                                 learning.activity_status(db)['counts'])
                self.assertEqual(message_count, db.execute('SELECT COUNT(*) FROM messages').fetchone()[0])
        wake.assert_not_called()

    def test_hermes_home_auto_import_can_start_empty(self):
        profile = self.root / 'hermes'
        profile.mkdir()
        self.configure(self.home, scope='home', selection='all', sources=['sessions'])
        self.enable(self.home)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['--hermes-home', str(profile), 'enable', str(self.home),
                                            '--auto-import']), 0)
        self.make_skill(self.home, 'later')
        entry = learning.config_for(self.home, hermes_home=profile)
        self.assertTrue(entry['auto_import'])
        loaded = learning.source_inventory(entry, hermes=True)
        self.assertTrue(learning.observe(self.home, 'hermes', 'session', 'read', 'user', 'Use later', [],
                                         hermes_home=profile))
        self.assertTrue(learning.observe(self.home, 'hermes', 'session', 'read', 'assistant', 'Output', loaded,
                                         hermes_home=profile))
        self.assertTrue(learning.observe(self.home, 'hermes', 'session', 'feedback', 'user', 'It works.', [],
                                         target_turn='read', hermes_home=profile))
        self.assertTrue(learning.observe(self.home, 'hermes', 'session', 'feedback', 'assistant', 'Thanks', [],
                                         hermes_home=profile))
        with patch.object(learning, 'wake'):
            stats = learning.import_hermes(self.home, profile, completed_session='session', automatic=True)
        self.assertEqual(stats['imported'], 1)

    def test_active_hermes_profile_discovers_only_its_own_hermes_skills(self):
        default = self.make_skill(self.home, 'default-only', '.hermes/skills')
        sibling = self.make_skill(self.home, 'sibling-only', '.hermes/profiles/other/skills')
        profile = self.home / '.hermes/profiles/work'
        active_root = profile / 'skills'
        active = self.make_skill(profile, 'active-only', 'skills/research')
        self.make_skill(profile, 'bundled', 'skills')
        (active_root / '.bundled_manifest').write_text('bundled:hash\n')
        codex = self.make_skill(self.home, 'codex-local', '.codex/skills')
        opencode = self.make_skill(self.home, 'opencode-local', '.config/opencode/skills')
        self.configure(self.home, scope='home', selection='all', sources=['sessions'])
        self.enable(self.home)
        self.enable(self.home, '--hermes-home', str(profile))

        shared = learning.config_for(self.home)
        self.assertEqual(set(shared['skills']), {default.name, codex.name, opencode.name})
        named = learning.config_for(self.home, hermes_home=profile)
        self.assertEqual(set(named['skills']), {active.name, codex.name, opencode.name})
        self.assertEqual(learning.skill_source(named, named['skills'][active.name]), active)
        other = learning.config_for(self.home, enrolling=True, hermes_home=sibling.parents[1])
        self.assertEqual(set(other['skills']), {sibling.name, codex.name, opencode.name})

        later = self.make_skill(profile, 'added-after-enable', 'skills')
        self.assertIn(later.name, learning.config_for(self.home, hermes_home=profile)['skills'])
        self.assertNotIn(later.name, learning.config_for(self.home)['skills'])

    def test_named_hermes_profile_can_import_verified_home_evidence(self):
        profile = self.home / '.hermes/profiles/work'
        other = self.home / '.hermes/profiles/other'
        self.make_skill(self.home, 'demo', '.hermes/skills')
        source = self.make_skill(profile, 'demo', 'skills')
        self.make_skill(other, 'demo', 'skills')
        self.configure(self.home, scope='home', selection='all', sources=['sessions'],
                       hermes_skill_home='.hermes/profiles/work')
        self.enable(self.home)
        shared = learning.config_for(self.home)
        self.assertEqual(learning.skill_source(shared, shared['skills']['demo']), source)
        for active, expected in ((profile, 1), (other, 0)):
            with self.subTest(active=active.name):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(learning.main(['--hermes-home', str(active), 'enable', str(self.home),
                                                    '--auto-import']), 0)
                observed = learning.config_for(self.home, hermes_home=active)
                versions = learning.source_inventory(observed, hermes=True)
                session = active.name
                self.assertTrue(learning.observe(self.home, 'hermes', session, 'read', 'user', 'Use demo', [],
                                                 hermes_home=active))
                self.assertTrue(learning.observe(self.home, 'hermes', session, 'read', 'assistant', 'Output', versions,
                                                 hermes_home=active))
                self.assertTrue(learning.observe(self.home, 'hermes', session, 'feedback', 'user', 'It works.', [],
                                                 target_turn='read', hermes_home=active))
                self.assertTrue(learning.observe(self.home, 'hermes', session, 'feedback', 'assistant', 'Thanks', [],
                                                 hermes_home=active))
                with patch.object(learning, 'wake'):
                    result = learning.import_hermes(self.home, active, completed_session=session, automatic=True)
                self.assertEqual(result['imported'], expected)
                self.assertEqual(result['skipped'], 1 - expected)

    def test_periodic_script_draft_uses_configured_hermes_source_for_apply_and_rollback(self):
        from scripts import learning_candidates, learning_periodic
        from scripts.utils import tree_hash

        profile = self.home / '.hermes/profiles/work'
        source = self.make_skill(profile, 'demo', 'skills')
        tests = [['/bin/bash', '{candidate}/scripts/new.sh']]
        self.configure(self.home, scope='home', selection='all', hermes_skill_home='.hermes/profiles/work',
                       skills={'demo': {'editable': ['scripts/*.sh'], 'tests': tests}})
        self.enable(self.home)
        config = learning.config_for(self.home)
        directory = config['state'] / 'periodic-reviews' / '1' / 'demo'
        before = tree_hash(source)

        def propose(_prompt, output, *_args, **_kwargs):
            write_json(output / 'response.txt', {'rationale': 'Add a local fixture.', 'changes': [
                {'path': 'scripts/new.sh', 'content': 'printf fixed\\n'},
            ]})
            return {'status': 'completed'}

        with (learning.connection(config) as db,
              patch.object(learning_periodic, 'run_model', side_effect=propose),
              patch.object(learning_periodic, 'require_model_consent')):
            candidate = learning_periodic._draft(
                config, {'name': 'demo', 'active_hash': before}, {'codex': {'model': 'gpt-test'}},
                config['skills']['demo'], {}, source, source, [{'id': 'case', 'prompt': 'Print fixed.'}],
                {'case': 'Approved correction'}, 'scope-fixture', directory, lambda: None, db=db,
            )
        self.assertTrue(candidate['requires_manual_apply'])
        self.assertEqual(str(source), candidate['target_path'])
        with (patch('scripts.learning_promotion._run_isolated_tests') as execute,
              patch('scripts.harness.resolve_harness', return_value=None), redirect_stdout(io.StringIO())):
            with self.assertRaisesRegex(ValueError, 'candidate_scope_denied'):
                learning_candidates.apply_candidate(candidate_id=candidate['id'], state_dir=config['state'],
                                                     project_root=self.home, manual=True, allowed_tests=tests,
                                                     enrolled_source=profile / 'skills' / 'other')
            execute.assert_not_called()
            self.assertEqual(learning.main(['apply', str(self.home), candidate['id']]), 0)
            execute.assert_called_once()
            self.assertEqual(execute.call_args.args[2], tests)
            self.assertEqual(candidate['candidate_hash'], tree_hash(source))
            self.assertEqual(learning.main(['rollback', str(self.home), '--candidate', candidate['id']]), 0)
        self.assertEqual(before, tree_hash(source))

    def test_home_link_preview_uses_the_active_hermes_profile(self):
        profile = self.home / '.hermes/profiles/work'
        source = self.make_skill(self.root, 'external', 'sources')
        aliases = profile / 'skills/research'
        aliases.mkdir(parents=True)
        (aliases / 'external').symlink_to(source, target_is_directory=True)
        self.configure(self.home, scope='home', selection='all', sources=['sessions'])
        raw = {'scope': 'home', 'selection': 'all'}
        default = learning.config_for(self.home, enrolling=True)
        named = learning.config_for(self.home, enrolling=True, hermes_home=profile)
        self.assertEqual(learning.linked_root_preview(default, raw)['candidates'], [])
        self.assertEqual(learning.linked_root_preview(named, raw)['candidates'], [{
            'root': str(source.parent),
            'links': [{'source': '.hermes/profiles/work/skills/research/external', 'target': str(source)}],
        }])

    def test_hermes_skill_home_is_home_relative_and_requires_automatic_home_scope(self):
        for scope, selection, path in (
            ('project', 'all', '.hermes/profiles/work'),
            ('home', 'explicit', '.hermes/profiles/work'),
            ('home', 'all', '/tmp/profile'),
            ('home', 'all', '../profile'),
        ):
            with self.subTest(scope=scope, selection=selection, path=path):
                root = self.home if scope == 'home' else self.project
                self.configure(root, scope=scope, selection=selection, hermes_skill_home=path)
                with self.assertRaisesRegex(ValueError, 'hermes_skill_home'):
                    learning.config_for(root, enrolling=True)

    def test_defaults_allow_bulk_model_setup_while_pinning_approval_to_each_skill_source(self):
        self.configure(self.project, selection='all', defaults={
            'train': 'evals/{skill}/train.json', 'holdout': 'evals/{skill}/holdout.json',
            'harnesses': {'codex': {'model': 'gpt-test'}},
        })
        first = self.make_skill(self.project, 'first')

        def datasets(name):
            for split in ('train', 'holdout'):
                write_json(self.project / 'evals' / name / f'{split}.json', {
                    'evals': [{'id': split, 'prompt': f'Use {name} for {split}', 'expectations': []}],
                })

        datasets('first')
        self.make_skill(self.project, 'without-data')
        self.enable(self.project)
        self.make_skill(self.project, 'later')
        datasets('later')
        config = learning.config_for(self.project)
        self.assertEqual(set(config['approval']), {'first'})
        self.assertEqual(config['skills']['later']['train'], 'evals/later/train.json')
        old = learning.require_model_approval(config, name='first')
        self.assertTrue(learning.approval_still_current(config, old, name='first'))
        with self.assertRaisesRegex(ValueError, 're-enable'):
            learning.require_model_approval(config, name='later')
        new_location = self.project / '.codex/skills/first'
        new_location.parent.mkdir(parents=True)
        first.rename(new_location)
        moved = learning.config_for(self.project)
        self.assertEqual(moved['skills']['first']['source'], '.codex/skills/first')
        with self.assertRaisesRegex(ValueError, 'source changed'):
            learning.require_model_approval(moved, name='first')
