"""Model launchd state without registering any real login jobs."""

from pathlib import Path
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plugins/skillcraft/skills/skillcraft'))
from scripts import learning_launchagent as agent
from scripts import scheduler_opencode
from scripts.runtime import opencode_runner_command


class LaunchAgentTest(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(temporary).resolve()
        self.source = self.home / 'installed' / 'skillcraft'
        self.entry = self.source / 'scripts/learning.py'
        self.entry.parent.mkdir(parents=True)
        shutil.copyfile(agent.__file__, self.entry.with_name('learning_launchagent.py'))
        self.entry.write_text('print("synthetic learning")\n')
        self.plist = self.home / 'Library/LaunchAgents' / f'{agent.LABEL}.plist'
        self.python = self.home / 'python'
        self.python.write_text('#!/bin/sh\nexit 0\n')
        self.python.chmod(0o700)
        self.loaded = None
        self.commands = []
        self.failure = None
        self.partial_bootstrap = False
        self.gui = True
        self.enterContext(patch.object(agent.sys, 'platform', 'darwin'))
        self.enterContext(patch.multiple(
            agent, _home=lambda: self.home, _launchctl=self.launchctl,
            _python=lambda: self.python, SOURCE=self.source,
        ))
        if not Path('/usr/bin/plutil').is_file():
            self.enterContext(patch.object(agent, '_command', return_value=self.response()))

    def response(self, code=0, stdout='', stderr=''):
        return subprocess.CompletedProcess([], code, stdout, stderr)

    def launchctl(self, operation, target, *args):
        self.commands.append(operation)
        if operation == 'print':
            if target.count('/') == 1:
                return self.response(0 if self.gui else 113)
            if self.loaded is None:
                return self.response(113)
            arguments, path = self.loaded
            lines = '\n    '.join(arguments)
            return self.response(stdout=f'path = {path}\narguments = {{\n    {lines}\n}}\n')
        failure = self.failure == operation
        if failure:
            self.failure = None
        if operation == 'bootstrap' and (not failure or self.partial_bootstrap):
            path = Path(args[0])
            self.loaded = (plistlib.loads(path.read_bytes())['ProgramArguments'], path)
        if operation == 'bootout' and not failure:
            self.loaded = None
        return self.response(5 if failure else 0)

    def test_install_status_remove_and_cache_replacement(self):
        self.assertFalse(agent.active())
        self.assertEqual(self.commands, [])
        self.assertTrue(agent.manage('install')['active'])
        job = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(job['ProgramArguments'][-1], 'scheduler-tick')
        self.assertEqual(job['ProgramArguments'][-6:-3], ['-I', '-S', '-B'])
        self.assertTrue(job['RunAtLoad'])
        self.assertEqual(job['StartInterval'], 60)
        self.assertEqual(self.plist.stat().st_mode & 0o777, 0o600)
        script = Path(job['ProgramArguments'][-2])
        self.assertNotEqual(script, self.entry)
        self.assertEqual(script.read_bytes(), self.entry.read_bytes())
        self.assertEqual(script.stat().st_mode & 0o777, 0o600)
        agent.manage('install')
        self.assertEqual(self.commands.count('bootstrap'), 1)
        shutil.rmtree(self.source)
        self.assertTrue(agent.active())
        self.assertFalse(agent.manage('remove')['installed'])
        self.assertIsNone(self.loaded)
        self.assertFalse(self.plist.exists())
        self.assertFalse(agent.manage('remove')['active'])

    def test_active_job_only_replaces_the_timer_for_its_own_registry(self):
        from scripts import learning_scheduler as scheduler

        self.assertTrue(agent.manage('install')['active'])
        other = self.home / 'independent-home'
        other.mkdir()
        alias = self.home / 'alias'
        alias.symlink_to(self.home, target_is_directory=True)
        for root in (self.home, alias):
            with patch.object(Path, 'home', return_value=root):
                self.assertEqual('launchagent', scheduler._mechanism())
        before = len(self.commands)
        with patch.object(Path, 'home', return_value=other):
            self.assertEqual('idle-timer', scheduler._mechanism())
            self.assertTrue(scheduler._standard_timer_allowed())
        self.assertEqual(before, len(self.commands))

    def test_status_distinguishes_plist_from_loaded_service(self):
        agent.manage('install')
        self.loaded = None
        state = agent.manage('status')
        self.assertTrue(state['installed'])
        self.assertFalse(state['active'])
        self.assertTrue(agent.manage('install')['active'])

    def test_refuses_to_reuse_modified_runtime(self):
        agent.manage('install')
        script = Path(self.loaded[0][-2])
        script.write_text('raise RuntimeError("modified snapshot")\n')
        self.assertFalse(agent.active())
        self.assertIn('Snapshot changed', agent.manage('status')['reason'])
        with self.assertRaisesRegex(ValueError, 'Existing scheduler snapshot was modified'):
            agent.manage('install')
        self.assertNotIn('bootout', self.commands)

    def test_real_verifier_checks_snapshot_before_running_entrypoint(self):
        agent.manage('install')
        args = [sys.executable, *self.loaded[0][-6:]]
        first = subprocess.run(args, text=True, capture_output=True, timeout=15)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout.strip(), 'synthetic learning')
        Path(args[-2]).write_text('print("unexpected execution")\n')
        rejected = subprocess.run(args, text=True, capture_output=True, timeout=15)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn('Snapshot changed', rejected.stderr)
        self.assertEqual(rejected.stdout, '')

    def test_standalone_runner_ignores_invalid_outer_manifests(self):
        package = self.home / 'standalone'
        runner = package / 'skills/skillcraft/scripts/opencode-runner'
        runner.mkdir(parents=True)
        manifest = package / 'package.json'
        for contents in ('{', '[]', '{"name":"other"}', '[' * 2000 + ']' * 2000):
            manifest.write_text(contents)
            self.assertEqual(list(scheduler_opencode._installations(runner)), [runner / 'node_modules'])
        manifest.unlink()
        manifest.symlink_to(self.entry)
        self.assertEqual(list(scheduler_opencode._installations(runner)), [runner / 'node_modules'])

    def test_snapshot_without_node_never_searches_for_tsx(self):
        state = self.home / 'scheduler'
        state.mkdir(mode=0o700)
        outside = self.home / 'node_modules/.bin/tsx'
        outside.parent.mkdir(parents=True)
        outside.write_text('must stay outside the snapshot')
        with patch.object(scheduler_opencode.shutil, 'which', return_value=None):
            entry = agent._snapshot(self.source, state)
        agent._verify_runtime(entry)
        with self.assertRaisesRegex(RuntimeError, 'reinstall scheduler-agent'):
            opencode_runner_command(entry.parent / 'opencode-runner')

    def test_partial_opencode_installation_does_not_inspect_node(self):
        state = self.home / 'scheduler'
        state.mkdir(mode=0o700)
        runner = self.entry.parent / 'opencode-runner'
        client = runner / 'node_modules/@opencode/client'
        client.mkdir(parents=True)
        (runner / 'package-lock.json').write_text(json.dumps({'packages': {
            '': {'dependencies': {'@opencode/client': '1.0.0'}},
            'node_modules/@opencode/client': {'version': '1.0.0'},
        }}))
        (client / 'package.json').write_text('{"name": "@opencode/client", "version": "0.0.0"}')
        with (patch.object(scheduler_opencode.platform, 'machine', return_value='arm64'),
              patch.object(scheduler_opencode.shutil, 'which', side_effect=AssertionError('unexpected Node lookup'))):
            entry = agent._snapshot(self.source, state)
        agent._verify_runtime(entry)
        with self.assertRaisesRegex(RuntimeError, 'reinstall scheduler-agent'):
            opencode_runner_command(entry.parent / 'opencode-runner')

    def test_snapshot_includes_bundled_runner_and_node_pin_in_verification(self):
        state = self.home / 'scheduler with spaces'
        state.mkdir(mode=0o700)
        node = self.home / 'node'
        node.touch(mode=0o700)
        compiler_name = '@esbuild/darwin-arm64'
        source_runner = self.entry.parent / 'opencode-runner'
        source_runner.mkdir()
        (source_runner / 'src').mkdir()
        main = source_runner / 'src/main.ts'
        main.write_text('export const synthetic = true;')
        (source_runner / 'package.json').write_text('{}')
        (source_runner / 'package-lock.json').write_text(json.dumps({'packages': {
            '': {'dependencies': {'@opencode/client': '1.0.0'}},
            f'node_modules/{compiler_name}': {'version': '1.0.0'},
            'node_modules/@opencode/client': {'version': '1.0.0'},
        }}))
        for package_name in (compiler_name, '@opencode/client'):
            package = source_runner / 'node_modules' / package_name
            package.mkdir(parents=True)
            (package / 'package.json').write_text(json.dumps({'name': package_name, 'version': '1.0.0'}))
        compiler = source_runner / 'node_modules' / compiler_name / 'bin/esbuild'
        compiler.parent.mkdir()
        compiler.touch(mode=0o700)
        client = source_runner / 'node_modules/@opencode/client/index.js'
        client.write_text('export const synthetic = true;')
        digests = {}
        for name in (compiler_name, '@opencode/client'):
            with tempfile.TemporaryDirectory(dir=self.home) as projection:
                digests[name] = agent._snapshot_tree(source_runner / 'node_modules' / name, Path(projection))
        (source_runner / scheduler_opencode.INTEGRITY).write_text(json.dumps({
            'lock_sha256': hashlib.sha256((source_runner / 'package-lock.json').read_bytes()).hexdigest(),
            'packages': digests,
        }))
        calls = []

        def fake_build(command, *, cwd, env, **kwargs):
            calls.append(command)
            self.assertEqual(env, {})
            if command[1] == '--version':
                return self.response(stdout=b'v22.0.0\n')
            if command[1] == '--no-global-search-paths':
                return self.response(2, stderr=b'Usage: tsx src/main.ts /absolute/request.json\n')
            if command[1] == 'src/main.ts':
                self.assertTrue((cwd / 'node_modules/@opencode/client/package.json').is_file())
                (cwd / scheduler_opencode.BUNDLE).write_text('/* synthetic ESM */')
                meta = {'inputs': {'node_modules/@opencode/client/index.js': {}}, 'outputs': {}}
                Path(command[-1].removeprefix('--metafile=')).write_text(json.dumps(meta))

        with (patch.object(scheduler_opencode, 'NODE_INSTALLATIONS', (self.home,)),
              patch.object(scheduler_opencode.platform, 'machine', return_value='arm64'),
              patch.object(scheduler_opencode.shutil, 'which', return_value=str(node)),
              patch.object(scheduler_opencode.subprocess, 'run', side_effect=fake_build)):
            for file in (client, compiler):
                with self.subTest(tampered=file.name):
                    original = file.read_bytes()
                    file.write_bytes(original + b'\n# tampered')
                    # The shared job remains usable, but no unverified input
                    # enters the snapshot or reaches the compiler.
                    core = agent._snapshot(self.source, state)
                    agent._verify_runtime(core)
                    rejected = core.parent / 'opencode-runner'
                    self.assertFalse((rejected / scheduler_opencode.BUNDLE).exists())
                    self.assertFalse((rejected / 'node_modules').exists())
                    with self.assertRaisesRegex(RuntimeError, 'Node.js 22'):
                        opencode_runner_command(rejected)
                    self.assertEqual(calls, [])
                    file.write_bytes(original)
            entry = agent._snapshot(self.source, state)
            self.assertEqual(agent._snapshot(self.source, state), entry)
            runner = entry.parent / 'opencode-runner'
            bundle = runner / scheduler_opencode.BUNDLE
            # A client without local Node modules refreshes the same runner.
            shutil.rmtree(source_runner / 'node_modules')
            self.entry.write_text('print("refreshed")')
            refreshed = agent._snapshot(self.source, state, previous=entry)
            self.assertNotEqual(refreshed, entry)
            agent._verify_runtime(refreshed)
            self.assertEqual((refreshed.parent / 'opencode-runner' / bundle.name).read_bytes(), bundle.read_bytes())
            main.write_text('export const changed = true;')
            changed = agent._snapshot(self.source, state, previous=entry)
            agent._verify_runtime(changed)
            self.assertFalse((changed.parent / 'opencode-runner' / bundle.name).exists())
            self.assertEqual((changed.parent / 'opencode-runner/src/main.ts').read_bytes(), main.read_bytes())
            shutil.rmtree(self.source)
            self.assertFalse((runner / 'node_modules').exists())
            expected = [str(node), '--no-global-search-paths', str(bundle)]
            self.assertEqual(opencode_runner_command(runner), expected)
            checks = ['--version', '--no-global-search-paths']
            self.assertEqual([cmd[1] for cmd in calls], ['src/main.ts', *checks] * 2 + checks)
            agent._verify_runtime(entry)
            node.write_text('replacement bytes at same path')
            with self.assertRaisesRegex(RuntimeError, 'reinstall scheduler-agent') as error:
                opencode_runner_command(runner)
            self.assertIn('executable changed', str(error.exception.__cause__))
            bundle.write_text('/* tampered */')
            with self.assertRaisesRegex(ValueError, 'Snapshot changed'):
                agent._verify_runtime(entry)

    def test_worker_relocates_only_identical_node_without_rewriting_snapshot(self):
        runner = self.home / ('runtime-' + 'a' * 64) / 'scripts/opencode-runner'
        runner.mkdir(parents=True)
        node = self.home / 'node'
        node.write_bytes(b'original')
        node.chmod(0o700)
        self.enterContext(patch.object(scheduler_opencode, 'NODE_INSTALLATIONS', (self.home,)))
        self.enterContext(patch.object(scheduler_opencode, 'NODE_SEARCH', str(self.home)))
        old = self.home / 'retired' / 'node'
        receipt = runner / scheduler_opencode.NODE_RECEIPT
        data = json.dumps({**scheduler_opencode._node_identity(node), 'path': str(old)})
        receipt.write_text(data)
        bundle = runner / scheduler_opencode.BUNDLE
        bundle.touch(mode=0o600)
        receipt.chmod(0o600)
        with patch.object(subprocess, 'run') as probe:
            node.write_bytes(b'replacement')
            with self.assertRaisesRegex(RuntimeError, 'Node.js 22'):
                opencode_runner_command(runner)
            probe.assert_not_called()
            node.write_bytes(b'original')
            # An unusable first match must not hide a working second one.
            broken = self.home / 'broken'
            broken.mkdir()
            shutil.copy2(node, broken / 'node')
            scheduler_opencode.NODE_SEARCH = os.pathsep.join(map(str, (broken, self.home)))
            version = self.response(stdout=b'v26.15.1\n')
            probe.side_effect = [version, self.response(1, stderr=b'Cannot load module'),
                                 version, self.response(2, stderr=b'Usage: tsx src/main.ts /absolute/request.json\n')]
            self.assertEqual(opencode_runner_command(runner), [str(node), '--no-global-search-paths', str(bundle)])
            self.assertEqual([call.args[0][1] for call in probe.call_args_list],
                             ['--version', '--no-global-search-paths'] * 2)
            self.assertEqual(receipt.read_text(), data)
            probe.side_effect = None
            probe.return_value = self.response(stdout=b'v21.9.9\n')
            with self.assertRaisesRegex(RuntimeError, 'Node.js 22'):
                opencode_runner_command(runner)
            # Even an unchanged 0.2.0 pin has not yet passed a version check.
            old.parent.mkdir()
            node.rename(old)
            with self.assertRaisesRegex(RuntimeError, 'Node.js 22'):
                opencode_runner_command(runner)

    def test_node_verification_requires_a_supported_version_and_working_bundle(self):
        node = self.home / 'node'
        node.touch(mode=0o700)
        with patch.object(scheduler_opencode, 'NODE_INSTALLATIONS', (self.home,)):
            identity = scheduler_opencode._node_identity(node)
            for version in (b'v21.99.99', b'node', b'v22.0.0-rc.1'):
                with self.subTest(version=version), patch.object(subprocess, 'run',
                        return_value=self.response(stdout=version)) as probe:
                    with self.assertRaisesRegex(ValueError, '22'):
                        scheduler_opencode._check_node(identity, self.home)
                    probe.assert_called_once()
            with patch.object(subprocess, 'run', side_effect=[
                    self.response(stdout=b'v23.2.1'), subprocess.CalledProcessError(1, 'node')]):
                with self.assertRaises(subprocess.CalledProcessError):
                    scheduler_opencode._check_node(identity, self.home)

    def test_missing_dependency_reenables_fallback_timer(self):
        dependency = self.source / 'scripts/learning_scheduler.py'
        dependency.write_text('"""Test scheduler."""\n')
        agent.manage('install')
        self.assertTrue(agent.active())
        Path(self.loaded[0][-2]).with_name(dependency.name).unlink()
        self.assertFalse(agent.active())
        self.assertTrue(agent.manage('status')['installed'])
        self.assertFalse(agent.manage('remove')['installed'])

    def test_update_uses_new_snapshot(self):
        agent.manage('install')
        original = self.loaded[0][-2]
        self.entry.write_text('print("updated learning")\n')
        self.assertTrue(agent.manage('install')['active'])
        replacement = self.loaded[0][-2]
        self.assertNotEqual(replacement, original)
        self.assertEqual(Path(replacement).read_bytes(), self.entry.read_bytes())

    def test_failed_first_install_clears_plist_and_partial_service(self):
        self.failure = 'bootstrap'
        self.partial_bootstrap = True
        with self.assertRaisesRegex(ValueError, 'Load scheduler failed'):
            agent.manage('install')
        self.assertIsNone(self.loaded)
        self.assertFalse(self.plist.exists())

    def test_failed_update_restores_previous_plist_and_service(self):
        agent.manage('install')
        previous, service = self.plist.read_bytes(), self.loaded
        self.entry.write_text('print("updated learning")\n')
        self.failure = 'bootstrap'
        self.partial_bootstrap = True
        with self.assertRaisesRegex(ValueError, 'Load scheduler failed'):
            agent.manage('install')
        self.assertEqual(self.plist.read_bytes(), previous)
        self.assertEqual(self.loaded, service)
        self.assertTrue(agent.active())

    def test_failed_update_never_restores_an_invalid_snapshot(self):
        agent.manage('install')
        Path(self.loaded[0][-2]).write_text('modified')
        self.entry.write_text('print("upgrade")\\n')
        self.failure = 'bootstrap'
        with self.assertRaisesRegex(ValueError, 'Snapshot changed'):
            agent.manage('install')
        self.assertIsNone(self.loaded)
        self.assertFalse(self.plist.exists())
        self.assertEqual(self.commands.count('bootstrap'), 2)

    def test_failed_bootout_preserves_installation(self):
        agent.manage('install')
        previous, service = self.plist.read_bytes(), self.loaded
        self.failure = 'bootout'
        with self.assertRaisesRegex(ValueError, 'Unload scheduler failed'):
            agent.manage('remove')
        self.assertEqual(self.plist.read_bytes(), previous)
        self.assertEqual(self.loaded, service)

    def test_refuses_foreign_plist_and_service(self):
        self.plist.parent.mkdir(parents=True)
        foreign = plistlib.dumps({'Label': agent.LABEL, 'ProgramArguments': ['/usr/bin/true']})
        self.plist.write_bytes(foreign)
        self.plist.chmod(0o600)
        with self.assertRaisesRegex(ValueError, 'Existing plist'):
            agent.manage('remove')
        self.assertEqual(self.plist.read_bytes(), foreign)
        self.plist.unlink()
        self.loaded = (['/usr/bin/true'], self.plist)
        with self.assertRaisesRegex(ValueError, 'Existing launchd service'):
            agent.manage('install')
        self.assertNotIn('bootout', self.commands)

    def test_rejects_source_symlink_and_insecure_path(self):
        other = self.home / 'foreign.py'
        other.write_text('raise RuntimeError("foreign")\n')
        link = self.entry.with_name('foreign.py')
        link.symlink_to(other)
        with self.assertRaisesRegex(ValueError, 'Unsafe scheduler path'):
            agent.manage('install')
        link.unlink()
        self.source.chmod(0o777)
        with self.assertRaisesRegex(ValueError, 'Unsafe scheduler path'):
            agent.manage('install')
        self.assertNotIn('bootstrap', self.commands)

    def test_rejects_plist_symlink_and_insecure_installation_dir(self):
        agent.manage('install')
        foreign = self.home / 'foreign.plist'
        self.plist.rename(foreign)
        self.plist.symlink_to(foreign)
        with self.assertRaisesRegex(ValueError, 'Unsafe scheduler path'):
            agent.manage('remove')
        self.plist.unlink()
        foreign.rename(self.plist)
        self.plist.parent.chmod(0o777)
        with self.assertRaisesRegex(ValueError, 'Unsafe scheduler path'):
            agent.manage('remove')
        self.assertNotIn('bootout', self.commands)

    def test_missing_gui_domain_leaves_files_untouched(self):
        self.gui = False
        self.assertFalse(agent.manage('status')['active'])
        with self.assertRaisesRegex(ValueError, 'login session'):
            agent.manage('install')
        self.assertFalse((self.home / 'Library').exists())
        self.assertEqual(self.commands, ['print', 'print'])

    def test_non_macos_does_not_read_login_domain_or_write_files(self):
        with patch.object(agent.sys, 'platform', 'linux'):
            for action in ('status', 'install', 'remove'):
                self.assertFalse(agent.manage(action)['supported'])
            self.assertFalse(agent.active())
        self.assertEqual(self.commands, [])
        self.assertFalse((self.home / 'Library').exists())
