"""macOS plugin lifecycle with isolated homes, modelled launchd and no user dialogs."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from tests import test_learning_launchagent as fixtures
from scripts import learning_agent_lifecycle as lifecycle
from scripts import learning_launchagent as agent


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.LaunchAgentTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.job = fixture
        self.home = fixture.home
        self.state = self.home / lifecycle.STATE
        self.source = self.package('.codex/plugins/cache/fixture/skillcraft/0.1.3')
        self.toml = self.home / '.codex/config.toml'
        self.toml.write_text('[plugins."skillcraft@fixture"]\nenabled = true\n')
        self.enterContext(patch.object(agent, 'SOURCE', self.source))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / '.codex'),
                                     HERMES_HOME=str(self.home / '.hermes'), XDG_CACHE_HOME=str(self.home / '.cache'),
                                     SKILLCRAFT_LEARNING_INTERNAL=''))
        self.dialog = lifecycle._dialog
        self.ask = self.enterContext(patch.object(lifecycle, '_dialog', return_value=True))
        self.notify = self.enterContext(patch.object(lifecycle, '_notify'))
        self.timers = self.enterContext(patch.object(lifecycle, '_timers'))

    def package(self, name, version='0.1.3'):
        package = self.home / ('.hermes/plugins/skillcraft' if name == 'other' else name)
        source = package / 'skills/skillcraft'
        shutil.copytree(self.job.source, source)
        (package / 'package.json').write_text(json.dumps({'name': 'opencode-skillcraft', 'version': version}))
        (package / 'hooks').mkdir()
        for marker in ('hooks/learning_capture.py', 'opencode.js', 'plugin.yaml', '__init__.py'):
            (package / marker).touch()
        return source

    def entry(self):
        return Path(self.job.loaded[0][-2])

    def record(self):
        return lifecycle._read(self.state)

    def test_standard_is_one_decision_even_on_concurrent_first_run(self):
        self.ask.return_value = False
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lifecycle.activate, ('codex', 'hermes', 'opencode', 'codex')))
        self.ask.assert_called_once()
        self.assertEqual(self.record()['mode'], 'standard')
        self.assertEqual((self.state / lifecycle.RECEIPT).stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.job.plist.exists())
        self.assertNotIn('bootstrap', self.job.commands)
        self.timers.assert_not_called()
        self.assertTrue(agent.manage('install')['active'])
        self.assertTrue(lifecycle.watch_allowed())
        agent.manage('remove')
        lifecycle.activate('codex')
        self.assertFalse(lifecycle.watch_allowed())
        self.assertFalse(self.job.plist.exists())
        self.ask.assert_called_once()

    def test_missing_gui_wrong_home_internal_and_non_macos_do_not_prompt(self):
        with patch.object(agent.sys, 'platform', 'linux'):
            lifecycle.activate('codex')
        with patch.dict(os.environ, HOME=str(self.home / 'elsewhere')):
            lifecycle.activate('codex')
        with patch.dict(os.environ, SKILLCRAFT_LEARNING_INTERNAL='1'):
            lifecycle.activate('codex')
        self.job.gui = False
        lifecycle.activate('codex')
        self.ask.assert_not_called()
        self.assertFalse(self.state.exists())
        self.job.gui = True
        self.ask.side_effect = subprocess.TimeoutExpired('osascript', 130)
        lifecycle.activate('codex')
        self.assertFalse(self.job.plist.exists())
        self.assertEqual(self.record()['mode'], 'new')

    def test_shared_confirmation_refresh_and_no_older_client_downgrade(self):
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lifecycle.activate, ('codex', 'hermes', 'codex')))
        self.assertEqual(self.job.commands.count('bootstrap'), 1)
        self.ask.assert_called_once()
        first = self.entry()
        (self.source / 'scripts/learning.py').write_text('second')
        lifecycle.activate('codex')
        self.assertNotEqual(first, self.entry())
        self.assertEqual(self.entry().read_text(), 'second')
        other = self.package('other', '0.1.4')
        with patch.object(agent, 'SOURCE', other):
            lifecycle.activate('hermes')
        newer = self.entry()
        lifecycle.activate('codex')
        self.assertEqual(self.entry(), newer)
        self.assertEqual(self.job.commands.count('bootstrap'), 3)
        self.assertEqual(len(self.record()['installs']), 2)
        self.ask.assert_called_once()

    def test_old_venv_retries_only_a_supported_system_python_in_isolation(self):
        first, second = '/opt/homebrew/bin/python3', '/usr/local/bin/python3'
        with (patch.object(lifecycle.sys, 'argv', [lifecycle.__file__, 'opencode']),
              patch.object(agent, '_checked_python', side_effect=Path),
              patch.object(lifecycle.subprocess, 'run', side_effect=[
                  subprocess.CompletedProcess([], 1), subprocess.CompletedProcess([], 0)]) as probe,
              patch.object(lifecycle.os, 'execv', side_effect=SystemExit(0)) as launch):
            with self.assertRaises(SystemExit) as stop:
                lifecycle._retry_with_supported_python()
        self.assertEqual(stop.exception.code, 0)
        self.assertEqual([call.args[0][:4] for call in probe.call_args_list],
                         [[python, '-I', '-S', '-B'] for python in (first, second)])
        launch.assert_called_once_with(second, [second, '-I', '-S', '-B',
                                               str(Path(lifecycle.__file__).resolve()), 'opencode'])

    def test_failed_install_keeps_choice_and_warns_once(self):
        self.job.failure = 'bootstrap'
        lifecycle.activate('codex')
        self.assertFalse(agent.active())
        self.assertEqual(self.record()['mode'], 'autonomous')
        self.timers.assert_not_called()
        lifecycle.report_failure(unavailable=True)
        self.notify.assert_called_once()
        self.assertIn('cannot verify', self.notify.call_args.args[0])
        lifecycle.activate('codex')
        self.assertTrue(agent.active())
        self.assertNotIn('warning', self.record())
        self.ask.assert_called_once()

    def test_failed_refresh_restores_verified_copy(self):
        lifecycle.activate('codex')
        first = self.entry()
        self.job.failure = 'bootstrap'
        (self.source / 'scripts/learning.py').write_text('second')
        lifecycle.activate('codex')
        self.assertEqual(self.entry(), first)
        self.assertTrue(agent.active())
        self.assertIn('previous verified copy', self.record()['warning'])
        lifecycle.activate('codex')
        self.assertEqual(self.entry().read_text(), 'second')
        self.assertNotIn('warning', self.record())

    def test_same_version_sibling_refresh_retries_after_failed_replacement(self):
        lifecycle.activate('codex')
        other = self.package('other')
        with patch.object(agent, 'SOURCE', other):
            lifecycle.activate('hermes')
            self.job.failure = 'bootstrap'
            (other / 'scripts/learning.py').write_text('refresh')
            lifecycle.activate('hermes')
            self.assertNotEqual(self.entry().read_text(), 'refresh')
            self.assertIn('warning', self.record())
            lifecycle.activate('hermes')
            self.assertEqual(self.entry().read_text(), 'refresh')
            self.assertNotIn('warning', self.record())

    def test_codex_refresh_without_node_then_trusted_rebind_without_a_version_bump(self):
        from scripts import scheduler_opencode as op

        node = self.home / 'node'
        node.write_bytes(b'old')
        node.chmod(0o700)
        self.enterContext(patch.object(op, 'NODE_SEARCH', str(self.home)))
        self.enterContext(patch.object(op, 'NODE_INSTALLATIONS', (self.home,)))
        runner = self.source / 'scripts/opencode-runner'
        (runner / 'src').mkdir(parents=True)
        for name in ('package.json', 'package-lock.json', op.INTEGRITY):
            (runner / name).write_text('{}')

        def build(source, stage):
            (stage / 'scripts/opencode-runner' / op.BUNDLE).touch(mode=0o600)

        with patch.object(op, '_build_bundle', side_effect=build), patch.object(op, '_check_node'):
            lifecycle.activate('codex')
        old = self.entry()
        self.assertTrue(agent.manage('status')['opencode']['available'])
        node.unlink()
        (self.source / 'scripts/learning.py').write_text('refresh')
        with patch.object(op, '_build_bundle', side_effect=AssertionError('unexpected build')):
            lifecycle.activate('codex')
            waiting = self.entry()
            self.assertNotEqual(old, waiting)
            self.assertEqual(waiting.read_text(), 'refresh')
            status = agent.manage('status')
            self.assertTrue(status['active'])
            self.assertFalse(status['opencode']['available'])
            self.assertIn('Node.js 22', status['opencode']['reason'])
            node.write_bytes(b'new')
            node.chmod(0o700)
            with patch.object(op, '_check_node') as verify:
                with self.assertRaises(RuntimeError):
                    op.snapshot_command(waiting.parent / 'opencode-runner')
                verify.assert_not_called()
                verify.side_effect = ValueError('unsupported runtime')
                lifecycle.activate('codex')
                self.assertEqual(self.entry(), waiting)
                self.assertTrue(agent.active())
                verify.side_effect = None
                lifecycle.activate('codex')
                self.assertNotEqual(self.entry(), waiting)
                self.assertTrue(agent.manage('status')['opencode']['available'])
                lifecycle.activate('codex')
                self.assertEqual(verify.call_count, 2)
        self.ask.assert_called_once()
        agent._verify_runtime(old)
        agent._verify_runtime(waiting)

    def test_fallback_requires_the_same_verified_source(self):
        cache = self.source / 'scripts/__pycache__'
        cache.mkdir()
        (cache / 'learning.pyc').write_bytes(b'unmanaged')
        lifecycle.activate('codex')
        script = self.source / 'scripts/learning.py'
        self.entry().write_text('damage')
        entry = lifecycle.fallback_entry()
        self.assertEqual(entry.executable, self.job.python)
        fallback = entry.script
        self.assertEqual(fallback.parents[2], self.state / 'fallback')
        self.assertEqual(fallback.parents[1].name, self.entry().parents[1].name)
        self.assertFalse((fallback.parent / '__pycache__').exists())
        script.write_text('unknown bytes')
        self.assertEqual(lifecycle.fallback_entry(), entry)
        fallback.write_text('damaged reserve')
        self.assertIsNone(lifecycle.fallback_entry())

    def test_nonzero_exit_or_termination_and_damaged_snapshot_fail_closed(self):
        lifecycle.activate('codex')
        for failure in ('last exit code = 1', 'last terminating signal = Terminated: 15'):
            def bad(*args):
                result = self.job.launchctl(*args)
                result.stdout += '\n' + failure + '\n'
                return result
            with patch.object(agent, '_launchctl', bad):
                self.assertFalse(agent.active())
                lifecycle.report_failure()
                lifecycle.report_failure()
        self.notify.assert_called_once()
        self.entry().write_text('unexpected')
        self.assertFalse(agent.active())
        self.assertIsNone(agent.watch_entry())

    def test_verification_requires_a_new_completed_tick_even_for_reinstall(self):
        (self.source / 'scripts/learning_agent_lifecycle.py').touch()
        with patch.object(agent.time, 'monotonic', side_effect=[0, 16]):
            with self.assertRaisesRegex(ValueError, 'did not complete'):
                agent.manage('install')
        self.assertFalse(self.job.plist.exists())
        self.assertIsNone(self.job.loaded)

    def test_only_daemon_reports_completion_and_stale_receipt_fails_closed(self):
        (self.source / 'scripts/learning_agent_lifecycle.py').touch()
        with patch.object(agent, '_confirm'):
            agent.manage('install')
        self.assertFalse(agent.active())
        with patch.object(agent, 'SOURCE', self.entry().parents[1]):
            for report in ({'dry_run': True}, {'reason': 'registry_unavailable_or_invalid'}):
                with self.assertRaises(ValueError):
                    lifecycle.after_tick(report)
            self.assertFalse(agent.active())
            lifecycle.after_tick({'scopes': []})
            self.assertTrue(agent.active())
            heartbeat = agent._heartbeat(self.entry())
            os.utime(heartbeat, (1, 1))
            self.assertFalse(agent.active())
            lifecycle.after_tick({'scopes': []})
            self.assertTrue(agent.active())

    def test_private_receipt_cannot_be_forged_via_symlink(self):
        self.state.mkdir(mode=0o700, parents=True)
        target = self.home / 'other'
        target.write_text('{"schema":1,"mode":"autonomous","installs":{}}')
        (self.state / lifecycle.RECEIPT).symlink_to(target)
        lifecycle.activate('codex')
        self.ask.assert_not_called()
        self.assertFalse(self.job.plist.exists())
        self.assertFalse(lifecycle.watch_allowed())

    def _remove_last(self):
        lifecycle.activate('codex')
        self.ask.reset_mock()
        runtime = self.entry().parents[1]
        shutil.rmtree(self.source)
        with patch.object(agent, 'SOURCE', runtime), patch.object(lifecycle.subprocess, 'Popen') as spawn:
            lifecycle._maintenance(self.home, self.state)
            spawn.assert_not_called()
            self.assertIn('missing_since', self.record())
            with patch.object(lifecycle.time, 'time', return_value=self.record()['missing_since'] + 61):
                lifecycle._maintenance(self.home, self.state)
            spawn.assert_called_once()
            self.assertEqual(spawn.call_args.args[0][-1], 'retire')
        return runtime

    def test_only_last_disappearance_prompts_and_decline_is_durable(self):
        lifecycle.activate('codex')
        other = self.package('other')
        with patch.object(agent, 'SOURCE', other):
            lifecycle.activate('hermes')
        shutil.rmtree(other)
        with patch.object(agent, 'SOURCE', self.entry().parents[1]):
            lifecycle._maintenance(self.home, self.state)
            self.assertNotIn('missing_since', self.record())
        runtime = self._remove_last()
        self.ask.return_value = False
        with patch.object(agent, 'SOURCE', runtime):
            lifecycle.retire()
            lifecycle.retire()
        self.assertTrue(agent.active())
        self.ask.assert_called_once()
        self.assertTrue(self.record()['kept'])

    def test_reinstall_during_prompt_cancels_removal(self):
        runtime = self._remove_last()
        def restore(*_):
            shutil.copytree(self.job.source, self.source)
            return True
        self.ask.side_effect = restore
        with patch.object(agent, 'SOURCE', runtime):
            lifecycle.retire()
        self.assertTrue(agent.active())
        self.assertTrue(self.job.plist.exists())

    def test_opencode_removed_from_home_with_package_still_in_cache(self):
        config = self.home / '.config/opencode/opencode.json'
        config.parent.mkdir(parents=True)
        source = self.package('.cache/opencode/npm/fixture/1/node_modules/opencode-skillcraft')
        package = 'github:example/skillcraft#main::path:plugins/skillcraft'
        config.write_text(json.dumps({'plugins': [package]}))
        with (patch.dict(os.environ, XDG_CONFIG_HOME=str(self.home / '.config'), SKILLCRAFT_PLUGIN_SPEC=package),
              patch.object(agent, 'SOURCE', source)):
            lifecycle.activate('opencode')
        record = self.record()
        self.assertFalse(lifecycle._last_missing(record))
        config.write_text('{')
        with self.assertRaises(ValueError):
            lifecycle._last_missing(record)
        config.write_text(json.dumps({'plugins': []}))
        self.assertTrue(source.exists())
        self.assertTrue(lifecycle._last_missing(record))
        config.write_text('{}')
        self.assertTrue(lifecycle._last_missing(record))
        config.unlink()
        self.assertTrue(lifecycle._last_missing(record))

    def test_codex_cache_replacement_is_not_last_uninstall(self):
        lifecycle.activate('codex')
        self.package('.codex/plugins/cache/fixture/skillcraft/0.1.4', version='0.1.4')
        shutil.rmtree(self.source.parents[1])
        self.assertFalse(lifecycle._last_missing(self.record()))

    def test_marketplace_replacement_waits_for_activation_and_recovers_after_failure(self):
        lifecycle.activate('codex')
        old = self.entry()
        update = self.package('.codex/plugins/cache/fixture/skillcraft/0.1.4', '0.1.4')
        (update / 'scripts/learning.py').write_text('updated')
        # A second cached version alone does not identify a Marketplace upgrade.
        with patch.object(agent, 'SOURCE', old.parents[1]):
            lifecycle._maintenance(self.home, self.state)
        self.notify.assert_not_called()
        shutil.rmtree(self.source.parents[1])
        with patch.object(agent, 'SOURCE', update):
            status = agent.manage('status')
            self.assertTrue(status['active'])
            self.assertNotIn('warning', status)
            self.assertEqual(status['refresh']['installed_version'], '0.1.4')
            self.assertEqual(status['refresh']['running_version'], '0.1.3')
            self.assertEqual(status['refresh']['stage'], 'activation_required')
        with patch.object(agent, 'SOURCE', old.parents[1]):
            self.toml.write_text('[plugins."skillcraft@fixture"]\nenabled = false\n')
            lifecycle._maintenance(self.home, self.state)
            self.notify.assert_not_called()
            self.toml.write_text('[plugins."skillcraft@fixture"]\nenabled = true\n')
            for _ in range(2):
                lifecycle._maintenance(self.home, self.state)
        self.notify.assert_called_once()
        self.assertIn('Codex', self.notify.call_args.args[0])
        self.assertEqual(self.entry(), old)
        self.assertNotIn(str(update), self.record()['installs'])
        with patch.object(agent, 'SOURCE', update):
            for _ in range(2):
                self.job.failure = 'bootstrap'
                lifecycle.activate('codex')
            self.assertEqual(self.notify.call_count, 2)
            self.assertEqual(self.entry(), old)
            self.assertTrue(agent.active())
            refresh = agent.manage('status')['refresh']
            self.assertEqual(refresh['stage'], 'refresh_failed')
            self.assertEqual(refresh['running_version'], '0.1.3')
            self.assertIn('scheduler-agent install', refresh['reason'])
            record = self.record()
            del record['warning']
            lifecycle._save(self.state, record)
            self.assertEqual(agent.manage('status')['refresh']['stage'], 'refresh_pending')
        newer = self.package('.codex/plugins/cache/fixture/skillcraft/0.1.5', '0.1.5')
        (newer / 'scripts/learning.py').write_text('recovered')
        shutil.rmtree(update.parents[1])
        with patch.object(agent, 'SOURCE', newer):
            lifecycle.activate('codex')
            self.assertEqual(self.entry().read_text(), 'recovered')
            self.assertNotIn('warning', self.record())
            self.assertEqual(set(self.record()['installs']), {str(newer)})
            refresh = agent.manage('status')['refresh']
            self.assertEqual(refresh['stage'], 'current')
            self.assertEqual(refresh['running_version'], '0.1.5')
            self.job.loaded = None
            self.assertIsNone(agent.manage('status')['refresh']['running_version'])

    def test_update_builds_new_inputs_only_with_registered_opencode_dependencies(self):
        from scripts import scheduler_opencode as op

        config = self.home / '.config/opencode/opencode.json'
        config.parent.mkdir(parents=True)
        spec = 'github:example/skillcraft'
        config.write_text(json.dumps({'plugins': [spec]}))
        oc = self.package('.cache/opencode/npm/fixture/1/node_modules/opencode-skillcraft')
        newer = self.package('.codex/plugins/cache/fixture/skillcraft/0.1.4', '0.1.4')
        for package in (oc, newer):
            runner = package / 'scripts/opencode-runner'
            (runner / 'src').mkdir(parents=True)
            (runner / 'src/main.ts').write_text('old' if package == oc else 'updated')
            for name in ('package.json', 'package-lock.json', op.INTEGRITY):
                (runner / name).write_text('{}')
        node = self.home / 'node'
        node.write_bytes(b'node')
        node.chmod(0o700)

        def build(source, stage):
            if source == oc:
                runner = stage / 'scripts/opencode-runner'
                bundle = runner / op.BUNDLE
                bundle.write_bytes((runner / 'src/main.ts').read_bytes())
                bundle.chmod(0o600)

        self.enterContext(patch.object(op, 'NODE_SEARCH', str(self.home)))
        self.enterContext(patch.object(op, 'NODE_INSTALLATIONS', (self.home,)))
        self.enterContext(patch.object(op, '_check_node'))
        self.enterContext(patch.object(op, '_build_bundle', side_effect=build))
        with (patch.dict(os.environ, XDG_CONFIG_HOME=str(config.parent.parent), SKILLCRAFT_PLUGIN_SPEC=spec),
              patch.object(agent, 'SOURCE', oc)):
            lifecycle.activate('opencode')
            self.assertTrue(agent.manage('status')['opencode']['available'])
        with patch.object(agent, 'SOURCE', newer):
            lifecycle.activate('codex')
            current = self.entry()
            self.assertTrue(agent.manage('status')['opencode']['available'])
            self.assertEqual((current.parent / 'opencode-runner' / op.BUNDLE).read_text(),
                             (newer / 'scripts/opencode-runner/src/main.ts').read_text())
        with patch.object(agent, 'SOURCE', oc):
            lifecycle.activate('opencode')
            self.assertEqual(self.entry(), current)
            self.assertEqual(agent.manage('status')['refresh']['stage'], 'newer_running')
        # A registered client that changed on disk cannot provide dependencies
        # until it has been checked at its next trusted launch.
        original = (oc / 'scripts/learning.py').read_bytes()
        (oc / 'scripts/learning.py').write_text('changed')
        with patch.object(agent, 'SOURCE', newer):
            (newer / 'scripts/opencode-runner/src/main.ts').write_text('next')
            lifecycle.activate('codex')
            lifecycle.activate('codex')
            self.assertTrue(agent.active())
            self.assertFalse(agent.manage('status')['opencode']['available'])
            self.assertNotEqual(self.entry(), current)
            agent._verify_runtime(current)
            self.assertIsNotNone(op.snapshot_command(current.parent / 'opencode-runner'))
            self.notify.assert_called_once()
            self.assertIn('OpenCode', self.notify.call_args.args[0])
            (oc / 'scripts/learning.py').write_bytes(original)
            (newer / 'scripts/opencode-runner/src/main.ts').write_text('recovered')
            lifecycle.activate('codex')
            self.assertTrue(agent.manage('status')['opencode']['available'])
            self.assertNotIn('warning', self.record())
        config.write_text('{"plugins":[]}')
        with patch.object(agent, 'SOURCE', newer):
            (newer / 'scripts/opencode-runner/src/main.ts').write_text('without OpenCode')
            lifecycle.activate('codex')
            self.assertTrue(agent.active())
            self.assertFalse(agent.manage('status')['opencode']['available'])
        self.notify.assert_called_once()

    def test_manual_install_reports_version_only_for_a_matching_loaded_snapshot(self):
        agent.manage('install')
        self.assertEqual(agent.manage('status')['refresh']['running_version'], '0.1.3')
        record = self.record()
        record['runtime'] = 'runtime-' + '0' * 64
        lifecycle._save(self.state, record)
        status = agent.manage('status')
        self.assertTrue(status['active'])
        self.assertEqual(status['refresh']['stage'], 'unverified')
        self.assertIsNone(status['refresh']['running_version'])
        self.entry().chmod(0o644)
        status = agent.manage('status')
        self.assertFalse(status['active'])
        self.assertNotIn(str(self.home), json.dumps(status))

    def test_dependency_search_keeps_the_git_revision_and_retries_other_verified_sources(self):
        from scripts import scheduler_opencode as op

        config = self.home / '.config/opencode/opencode.json'
        config.parent.mkdir(parents=True)
        spec = 'github:pnpwin/skillcraft#main::path:plugins/skillcraft'
        config.write_text(json.dumps({'plugins': [spec]}))
        sources = [self.package(f'.cache/opencode/npm/fixture/{n}/node_modules/opencode-skillcraft')
                   for n in ('a', 'b')]
        for source in sources:
            with (patch.dict(os.environ, XDG_CONFIG_HOME=str(config.parent.parent), SKILLCRAFT_PLUGIN_SPEC=spec),
                  patch.object(agent, 'SOURCE', source)):
                lifecycle.activate('opencode')
        previous = self.entry()
        stage = self.home / 'stage'
        runner = stage / 'scripts/opencode-runner'
        runner.mkdir(parents=True)
        (runner / 'package-lock.json').write_text('{}')
        bundle = runner / op.BUNDLE

        def build(source, target):
            if source in (self.source, sources[0]):
                self.assertFalse(bundle.exists())
                bundle.write_text('partial')
                raise ValueError('incompatible dependencies')
            if source == sources[1]:
                self.assertFalse(bundle.exists())
                bundle.write_text('verified')

        with patch.object(op, '_build_bundle', side_effect=build), patch.object(op, '_find_node', return_value={}):
            op.prepare_bundle(self.source, stage, previous)
        self.assertTrue(bundle.exists())
        self.assertEqual(bundle.read_text(), 'verified')
        config.write_text(json.dumps({'plugins': [spec.replace('#main', '#' + 'a' * 40)]}))
        self.assertEqual(list(lifecycle.runner_dependencies(previous)), [])
        legacy = self.record()
        for item in legacy['installs'].values():
            item.pop('target', None)
        lifecycle._save(self.state, legacy)
        config.write_text(json.dumps({'plugins': [spec.split('#')[0]]}))
        self.assertEqual(list(lifecycle.runner_dependencies(previous)), [])

    def test_same_version_opencode_replacement_clears_superseded_failure(self):
        from scripts import scheduler_opencode as op

        config = self.home / '.config/opencode/opencode.json'
        config.parent.mkdir(parents=True)
        spec = 'github:pnpwin/skillcraft#main::path:plugins/skillcraft'
        config.write_text(json.dumps({'plugins': [spec]}))
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(config.parent.parent), SKILLCRAFT_PLUGIN_SPEC=spec))
        self.enterContext(patch.object(op, 'snapshot_command', return_value=['node']))
        def bundle(source, stage, previous):
            runner = stage / 'scripts/opencode-runner'
            runner.mkdir(mode=0o700)
            (runner / op.BUNDLE).touch(mode=0o600)

        self.enterContext(patch.object(op, 'prepare_bundle', side_effect=bundle))
        first, failed, replacement, identical = [
            self.package(f'.cache/opencode/npm/fixture/{name}/node_modules/opencode-skillcraft')
            for name in ('first', 'failed', 'replacement', 'identical')
        ]
        for source in (first, failed, replacement, failed, identical):
            starts = self.job.commands.count('bootstrap')
            with patch.object(agent, 'SOURCE', source):
                (source / 'scripts/learning.py').write_text(
                    'replacement' if source == identical else source.parents[3].name
                )
                if source == failed:
                    self.job.failure = 'bootstrap'
                lifecycle.activate('opencode')
                self.assertTrue(agent.active())
                if source == failed:
                    self.assertTrue(self.record()['installs'][str(source)]['pending'])
                    self.assertEqual(self.record()['warning'], lifecycle.REFRESH_FAILED)
                else:
                    self.assertNotIn('warning', self.record())
                    self.assertEqual(self.record()['current'], str(source))
                if source == identical:
                    self.assertEqual(self.job.commands.count('bootstrap'), starts)
        self.assertFalse(self.record()['installs'][str(failed)].get('pending'))
        self.assertNotIn('warning', self.record())

    def test_bad_prior_runner_can_be_rebuilt_without_reusing_it(self):
        from scripts import scheduler_opencode as op

        stage = self.home / 'stage'
        runner = stage / 'scripts/opencode-runner'
        runner.mkdir(parents=True)
        bundle = runner / op.BUNDLE

        def failed_retention(*args):
            bundle.write_text('partial')
            raise ValueError('prior receipt unavailable')

        def build(source, target):
            self.assertFalse(bundle.exists())
            bundle.write_text('rebuilt')

        with (patch.object(op, '_retain_bundle', side_effect=failed_retention),
              patch.object(op, '_build_bundle', side_effect=build), patch.object(op, '_find_node', return_value={})):
            op.prepare_bundle(self.source, stage, self.job.entry)
            self.assertEqual(bundle.read_text(), 'rebuilt')
            with self.assertRaisesRegex(ValueError, 'Reserved scheduler snapshot file'):
                op.prepare_bundle(self.source, stage, self.job.entry)

    def test_status_does_not_forward_paths_from_plist_or_launchctl(self):
        lifecycle.activate('codex')
        with patch.object(agent, '_launchctl', side_effect=OSError(str(self.home))):
            with self.assertRaises(ValueError) as failed:
                agent.manage('status')
            self.assertNotIn(str(self.home), str(failed.exception))
        self.job.plist.write_bytes(b'unknown plist')
        with self.assertRaises(ValueError) as failed:
            agent.manage('status')
        self.assertNotIn(str(self.home), str(failed.exception))

    def test_unregistered_package_cannot_replace_installed_job(self):
        lifecycle.activate('codex')
        first = self.entry()
        with patch.object(agent, 'SOURCE', self.package('project/plugin', '8.0.0')):
            for client in ('hermes', 'codex', 'opencode'):
                lifecycle.activate(client)
        self.assertEqual(self.entry(), first)
        self.assertEqual(len(self.record()['installs']), 1)

    def test_codex_disabled_is_installed_but_removed_with_stale_cache_is_not(self):
        lifecycle.activate('codex')
        self.toml.write_text('[plugins."skillcraft@fixture"]\nenabled = false\n')
        self.assertFalse(lifecycle._last_missing(self.record()))
        self.toml.write_text('')
        self.assertTrue(lifecycle._last_missing(self.record()))
        self.toml.unlink()
        self.assertTrue(lifecycle._last_missing(self.record()))

    def test_alternate_registered_profile_cannot_replace_user_runtime(self):
        lifecycle.activate('codex')
        first = self.entry()
        other = self.package('project/.codex/plugins/cache/fixture/skillcraft/9.9.9', version='9.9.9')
        (other / 'scripts/learning.py').write_text('unexpected change')
        profile = self.home / 'project/.codex'
        shutil.copyfile(self.toml, profile / 'config.toml')
        self.timers.reset_mock()
        with patch.dict(os.environ, CODEX_HOME=str(profile)), patch.object(agent, 'SOURCE', other):
            lifecycle.activate('codex')
            self.job.loaded = None
            lifecycle.activate('codex')
        self.timers.assert_not_called()
        self.assertEqual(agent.watch_entry(), agent.WatchEntry(self.job.python, first))
        self.assertEqual(self.record()['version'], [0, 1, 3])
        self.ask.assert_called_once()

    def test_confirmed_last_removal_preserves_private_journal(self):
        journal = self.home / 'journal.sqlite'
        journal.write_text('keep')
        runtime = self._remove_last()
        with patch.object(agent, 'SOURCE', runtime):
            lifecycle.retire()
        self.assertFalse(agent.active())
        self.assertFalse(self.job.plist.exists())
        self.assertFalse(lifecycle.watch_allowed())
        self.assertEqual(journal.read_text(), 'keep')

    def test_confirmation_must_be_exact_and_cannot_come_from_stdin(self):
        for value in ('standard', 'true', 'confirmed\nother', '', 'confirmed'):
            result = subprocess.CompletedProcess([], 0, stdout=value)
            with patch.object(lifecycle.subprocess, 'run', return_value=result) as run:
                self.assertEqual(self.dialog(lifecycle.OFFER, 'Enable', 'Standard'), value == 'confirmed')
            self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertIn('giving up after', run.call_args.args[0][2])
