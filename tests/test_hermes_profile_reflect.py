"""Exercise the registered Hermes completion hook and detached profile worker."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import closing, redirect_stdout
import fcntl
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from plugins import skillcraft
from scripts import (learning, learning_automation, learning_batch, learning_candidates,
                     learning_profile, learning_worker)
from scripts.runtime import model_consent
from scripts.utils import tree_hash, write_json


# A disposable runner confirms that the actual hook, CLI and detached worker
# select the normal Reflect path. No provider credentials or live model are used.
FIXTURE_RUNNER = '''
if "work" in sys.argv and "--lock-fd" in sys.argv:
    # Queue checks and follow-up launches can outlive worker.lock. Leave
    # this non-inheritable descriptor to the OS until process exit, since
    # an atexit callback can still run before other shutdown work.
    import fcntl
    _worker_runtime_fd = os.open(__file__, os.O_RDONLY)
    fcntl.flock(_worker_runtime_fd, fcntl.LOCK_SH)

def run_model(prompt, attempt, model, **options):
    import json
    import os
    from pathlib import Path
    from time import monotonic, sleep
    from scripts.learning_reflection import FIELDS
    profile = Path(__file__).resolve().parents[5]
    if (profile / "pause-model").is_file():
        (profile / "model-waiting").touch()
        deadline = monotonic() + 10
        while not (profile / "resume-model").is_file() and monotonic() < deadline:
            sleep(.01)
    require_model_consent()
    assert options["harness"] == "codex" and options["text_only"] and model == "fixture"
    assert os.environ["SKILLCRAFT_CODEX_HOME"] == str(Path.home() / "codex-fixture")
    attempt.mkdir(parents=True)
    (attempt / "request.json").write_text(json.dumps({"prompt": prompt, "harness": options["harness"]}))
    response = dict.fromkeys(FIELDS, "")
    response.update(decision="skip", matches=[], source_ids=[], reason="No verified result")
    (attempt / "response.txt").write_text(json.dumps(response))
    result = {"status": "completed"}
    (attempt / "run.json").write_text(json.dumps(result))
    return result
'''


class _ProfileFixture(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.owner = self.base / 'owner'
        self.owner.mkdir()
        self.project = self.base / 'project'
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.owner), learning.INTERNAL: '0'}))
        policy = learning_automation.automatic_policy('project', 'codex', 'fixture')
        policy['automation']['scheduler']['enabled'] = self.scheduler_enabled
        policy['automation']['harnesses']['codex']['codex_home'] = str(self.owner / 'codex-fixture')
        write_json(self.project / learning.CONFIG, policy)
        self.cli('enable', str(self.project))

    def cli(self, *args):
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(list(args)), 0)


class HermesProfilePriorityTest(_ProfileFixture):
    scheduler_enabled = True

    def test_temporary_read_failure_during_enrollment_check_is_not_a_withdrawal(self):
        from scripts import learning_priority as priority, learning_scheduler as scheduler
        from scripts import learning_timing_store as timing

        profile = self.base / 'connected'
        profile.mkdir(mode=0o700)
        self.cli('--hermes-home', str(profile), 'enable', str(self.project), '--auto-import')
        records = scheduler.registry.read()
        self.assertEqual({'project', 'hermes'}, {r['journal_kind'] for r in records.values()})
        for key, record in records.items():
            current = scheduler._current(record, clock_only=True)
            self.assertIsNotNone(current)
            with learning.connection(current) as db:
                seq = db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                                 "VALUES('hermes','local','test','user','{}')").lastrowid
                timing.begin(db, seq, {'live': True, 'provider': 'shared'})
            original = learning.read_regular

            def unavailable(path, **kwargs):
                if path == current['state'] / 'enabled':
                    raise PermissionError('temporary enrollment read error')
                return original(path, **kwargs)

            with (self.subTest(kind=record['journal_kind']),
                  patch.object(learning, 'read_regular', side_effect=unavailable),
                  patch.object(priority, 'live', side_effect=AssertionError('read before approval'))):
                self.assertEqual({priority.UNAVAILABLE}, priority.foreground(records={key: record}))
            if record['profile']:
                with patch.object(learning_profile, 'journal_stat', side_effect=PermissionError()):
                    self.assertEqual({priority.UNAVAILABLE}, priority.foreground(records={key: record}))
                with patch.object(learning_profile, 'automation_approval', side_effect=PermissionError()):
                    self.assertEqual({priority.UNAVAILABLE}, priority.foreground(records={key: record}))
            self.assertEqual({priority.resource('opencode', 'shared/demo')}, priority.foreground(records={key: record}))

    def test_withdrawal_of_either_grant_excludes_the_connected_journal(self):
        from scripts import learning_priority as priority, learning_scheduler as scheduler

        profile = self.base / 'withdrawn'
        profile.mkdir(mode=0o700)
        self.cli('--hermes-home', str(profile), 'enable', str(self.project), '--auto-import')
        record, = [r for r in scheduler.registry.read().values() if r['profile']]
        cached = scheduler._current(record, clock_only=True)
        self.assertIsNotNone(cached)
        with learning.connection(cached):
            pass
        local = Path(record['state']) / 'enabled'
        shared = learning.learning_state(self.project) / 'enabled'
        records = {scheduler.registry.key(record): record}
        original = learning.read_regular

        def unavailable(path, **kwargs):
            if path == withdrawn:
                return None
            if path == blocked:
                raise PermissionError('temporary marker read error')
            return original(path, **kwargs)

        for withdrawn, blocked in ((local, shared), (shared, local)):
            with self.subTest(local=withdrawn == local), patch.object(learning, 'read_regular', side_effect=unavailable):
                self.assertEqual(set(), priority.foreground(records=records))
                with patch.object(priority, 'live', side_effect=AssertionError('read after withdrawal')):
                    self.assertEqual(set(), priority.foreground(records=records, current=cached))
            with (self.subTest(journal=True, local=withdrawn == local),
                  patch.object(learning, 'read_regular', side_effect=unavailable),
                  patch.object(learning_profile, 'journal_stat', side_effect=PermissionError())):
                self.assertEqual(set(), priority.foreground(records=records))

    def test_cached_prompt_hint_stops_at_withdrawal_and_resumes_after_enable(self):
        from scripts import learning_priority as priority, learning_scheduler as scheduler
        from scripts import learning_timing_store as timing

        profile = self.base / 'connected'
        profile.mkdir(mode=0o700)
        home = learning_automation.automatic_policy('home', 'codex', 'fixture')
        home['automation']['harnesses']['codex']['codex_home'] = str(self.owner / 'codex-fixture')
        write_json(self.owner / learning.CONFIG, home)
        commands = {'home': ['enable', str(self.owner)], 'project': ['enable', str(self.project)],
                    'hermes': ['--hermes-home', str(profile), 'enable', str(self.project), '--auto-import']}
        self.cli(*commands['home'])
        self.cli(*commands['hermes'])
        scopes = scheduler.registry.read()
        self.assertEqual(set(commands), {r['journal_kind'] for r in scopes.values()})
        for key, record in scopes.items():
            kind = record['journal_kind']
            with self.subTest(kind=kind):
                cached = scheduler._current(record, clock_only=True)
                with learning.connection(cached) as db:
                    seq = db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                                     "VALUES('codex','local','test','user','{}')").lastrowid
                    timing.begin(db, seq, {'live': True, 'provider': 'shared'})
                records = {key: record}
                route = priority.resource('opencode', 'shared/demo')
                self.assertEqual({route}, priority.foreground(records=records, current=cached))
                with learning.connection(cached) as db:
                    (cached['state'] / 'enabled').unlink()
                    with patch.object(scheduler, '_journal', wraps=scheduler._journal) as journal:
                        self.assertEqual(set(), priority.foreground(records=records, current=cached))
                        self.assertTrue(scheduler.preflight_deferred(db, cached))
                        self.assertTrue(scheduler.defer_worker(cached))
                        self.assertNotIn(cached['state'], [c.args[0] for c in journal.call_args_list])
                self.cli(*commands[kind])
                self.assertEqual({route}, priority.foreground(records=records, current=cached))

    def test_inaccessible_marker_does_not_keep_a_missing_or_unsafe_peer_live(self):
        from scripts import learning_priority as priority, learning_scheduler as scheduler

        profile = self.base / 'former'
        profile.mkdir(mode=0o700)
        self.cli('--hermes-home', str(profile), 'enable', str(self.project), '--auto-import')
        original = learning.read_regular
        records = scheduler.registry.read()
        self.assertEqual({'project', 'hermes'}, {r['journal_kind'] for r in records.values()})
        for key, record in records.items():
            state = Path(record['state'])
            with learning.connection(scheduler._current(record, clock_only=True)):
                pass
            journal = state / 'journal.sqlite'
            saved = journal.with_suffix('.offline')

            def unavailable(path, **kwargs):
                if path == state / 'enabled':
                    raise PermissionError('temporary read error')
                return original(path, **kwargs)

            with (patch.object(learning, 'read_regular', side_effect=unavailable),
                  patch.object(priority, 'live', side_effect=AssertionError('read before approval'))):
                journal.rename(saved)
                with self.subTest(kind=record['journal_kind'], peer='missing'):
                    self.assertEqual(set(), priority.foreground(records={key: record}))
                    self.assertFalse(journal.exists())
                journal.symlink_to(saved)
                with self.subTest(kind=record['journal_kind'], peer='unsafe'):
                    self.assertEqual(set(), priority.foreground(records={key: record}))
                journal.unlink()
                saved.rename(journal)
                self.assertEqual({priority.UNAVAILABLE}, priority.foreground(records={key: record}))


class HermesProfileReflectTest(_ProfileFixture):
    # Native turns start their own workers. An idle timer would sleep past
    # the lifetime of the disposable project and its installed profiles.
    scheduler_enabled = False

    def install(self, name):
        profile = self.base / name
        plugin = profile / 'plugins/skillcraft'
        shutil.copytree(Path(skillcraft.__file__).parent, plugin, ignore=shutil.ignore_patterns('__pycache__'))
        runtime = plugin / 'skills/skillcraft/scripts/runtime.py'
        with runtime.open('a') as stream:
            stream.write(FIXTURE_RUNNER)
        self.addCleanup(self.wait_for_workers, profile, runtime)
        module_name = f'_skillcraft_profile_test_{name}'
        spec = importlib.util.spec_from_file_location(module_name, plugin / '__init__.py')
        module = importlib.util.module_from_spec(spec)
        self.enterContext(patch.dict(sys.modules, {module_name: module}))
        spec.loader.exec_module(module)
        context = Mock()
        context.session_surface.return_value = 'cli'
        context.session_cwd.return_value = str(self.project)
        constants = SimpleNamespace(get_hermes_home=lambda: profile)
        # A temporary patch.dict would also evict the in-process turn cache
        # as soon as the first registration returns.
        self.enterContext(patch.dict(sys.modules, hermes_constants=constants))
        module.register(context)
        self.cli('--hermes-home', str(profile), 'enable', str(self.project), '--auto-import')
        hooks = dict(call.args for call in context.register_hook.call_args_list)
        return profile, hooks

    def turn(self, hooks, turn, label, *, replay=False):
        prompt = f'Extract unique components with failed status from artifact {label}.'
        answer = f'Failed components from artifact {label}: gateway, billing.'
        ids = {'session_id': 'same-native-session', 'turn_id': turn}
        hooks['pre_llm_call'](**ids, user_message=prompt)
        reply = {'role': 'assistant', 'content': answer, 'message_uid': f'reply-{turn}'}
        for _ in range(2 if replay else 1):
            hooks['post_llm_call'](**ids, conversation_history=[reply], assistant_response=answer)

    def wait_for_workers(self, profile, runtime):
        from scripts.learning_scheduler import _held

        # periodic-turn starts a shared Project worker. Reflect uses the
        # profile journal. Both inherit worker.lock before importing runtime.
        locks = [learning.learning_state(self.project, home) / 'worker.lock' for home in (None, profile)]

        def finished():
            with runtime.open('rb') as guard:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
                return not any(_held(path) for path in locks)

        self.wait_for(finished, profile, 'Timed out waiting for detached workers to exit before cleanup')
        for label, lock in zip(('Project', profile.name), locks):
            self.assertFalse(_held(lock.with_name('timer.lock')), f'Idle timer still running for {label}')

    def wait_for(self, predicate, profile, failure='Profile worker did not reach the expected state'):
        from scripts.learning_scheduler import _held

        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            time.sleep(.025)
        details = [f'{failure} for {profile.name}.']
        for label, home in (('Project', None), ('Profile', profile)):
            state = learning.learning_state(self.project, home)
            held = _held(state / 'worker.lock')
            log = state / 'worker.log'
            details.append(f'{label} worker.lock held={held}, worker.log={log.read_text() if log.exists() else "missing"}')
        self.fail('\n'.join(details))

    def batch_state(self, profile):
        state = learning.learning_state(self.project, profile)
        with closing(sqlite3.connect(state / 'journal.sqlite', timeout=2)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_batches'").fetchone():
                return None
            return db.execute('SELECT status FROM learning_batches ORDER BY id DESC LIMIT 1').fetchone()

    def model_requests(self, profile):
        state = learning.learning_state(self.project, profile)
        return list(state.glob('batches/*/*/reflector/request.json'))

    def test_file_history_allows_only_parallel_reads_with_all_completions_before_the_write(self):
        from plugins.skillcraft.src.hermes import hermes_learning as adapter

        def call(name, *ids):
            return {'role': 'assistant', 'tool_calls': [{'id': key, 'function': {'name': name}} for key in ids]}

        def result(name, key):
            return {'role': 'tool', 'tool_call_id': key, 'tool_name': name}

        read, write = 'read_file', 'write_file'
        user = {'role': 'user', 'content': 'Query'}
        events = {key: {'tool': name, 'task_file': {'path': key}} for key, name in
                  [('call-b', read), ('call-a', read), ('call-out', write)]}
        turn = SimpleNamespace(user_message='Query', tool_events=events)
        history = [user, call(read, 'call-a', 'call-b'), result(read, 'call-a'), result(read, 'call-b'),
                   call(write, 'call-out'), result(write, 'call-out')]
        self.assertTrue(adapter._ordered_file_calls(history, turn))
        for bad in (history[:3] + history[4:], history[:3] + history[4:] + history[3:4],
                    history[:3] + [history[2]] + history[4:], history + history[4:]):
            self.assertFalse(adapter._ordered_file_calls(bad, turn))

    def test_file_tool_outputs_require_live_order_exact_bytes_and_no_extra_writer(self):
        profile, hooks = self.install('file-evidence')
        adapter = sys.modules[hooks['pre_llm_call'].__self__.__class__.__module__]
        self.enterContext(patch.object(adapter, '_native_terminal_is_local', return_value=True))
        files = SimpleNamespace(_resolve_or_none=lambda name, _: str(self.project / name))
        self.enterContext(patch.dict(sys.modules, {'tools.file_tools': files}))
        state = learning.learning_state(self.project, profile)
        for scenario in ('valid', 'changed', 'foreign', 'unverified', 'missing', 'parallel', 'second', 'denied'):
            label = scenario
            src, dst = f'{label}.json', f'{label}-out.json'
            write_json(self.project / src, [{'region': 'b', 'stage': 'ready'}, {'region': 'a', 'stage': 'idle'}])
            prompt = (f'Из файла {src} выбери уникальные значения поля region, где stage = "ready". '
                      f'Сохрани результат в {dst} в виде JSON-массива.')
            ids = {'session_id': f'file-{label}', 'turn_id': label}
            hooks['pre_llm_call'](**ids, user_message=prompt)
            history = [{'role': 'user', 'content': prompt}]

            def tool(name, args, result, status='ok'):
                uid = f'call-{len(history)}'
                history.append({'role': 'assistant', 'tool_calls': [{'id': uid, 'function': {'name': name}}]})
                hooks['post_tool_call'](**ids, tool_name=name, args=args, result=json.dumps(result),
                                        tool_call_id=uid, status=status)
                history.append({'role': 'tool', 'tool_name': name, 'tool_call_id': uid})

            tool('read_file', {'path': src}, {'not_found': False, 'content': 'private read content'})
            if scenario == 'denied':
                tool('execute_code', {}, {'error': 'Blocked before dispatch'}, 'blocked')
                tool('terminal', {}, {'status': 'blocked', 'error': 'BLOCKED: not run', 'exit_code': -1}, 'error')
                tool('read_file', {'path': dst}, {'not_found': True, 'error': 'File not found'}, 'error')
            output = '["b"]'
            (self.project / dst).write_text(output if scenario != 'changed' else '[ "b" ]')
            target = str(self.project / ('elsewhere.json' if scenario == 'foreign' else dst))
            for _ in range(2 if scenario == 'second' else 1):
                tool('write_file', {'path': dst, 'content': output}, {
                    'bytes_written': len(output), 'verified': scenario != 'unverified',
                    'resolved_path': target, 'files_modified': [target],
                })
            if scenario == 'missing':
                history.pop()
            if scenario == 'parallel':
                history[1]['tool_calls'].extend(history[3]['tool_calls'])
            reply = {'role': 'assistant', 'content': 'Finished.', 'message_uid': 'reply-' + label}
            hooks['post_llm_call'](**ids, conversation_history=[*history, reply], assistant_response=reply['content'])
            with closing(sqlite3.connect(state / 'journal.sqlite')) as db:
                row = db.execute('SELECT status,receipt FROM task_checks WHERE turn=?', (label,)).fetchone()
                self.assertIsNotNone(row, label)
                expected = ('verified' if scenario in ('valid', 'denied') else
                            'result_mismatch' if scenario == 'changed' else 'missing_evidence')
                self.assertEqual(row[0], expected, label)
                self.assertNotIn('private read content', row[1] or '')
                self.assertNotIn(target, row[1] or '')

    def test_registered_completions_stay_in_each_profile_after_replay(self):
        profiles = [self.install('primary'), self.install('secondary')]
        for profile, hooks in profiles:
            self.turn(hooks, 'one', f'{profile.name}-alpha')
            self.assertEqual(self.model_requests(profile), [])
            self.turn(hooks, 'two', f'{profile.name}-beta', replay=True)

        for profile, _ in profiles:
            self.wait_for(lambda: self.batch_state(profile) == ('done',), profile)
            inputs = self.model_requests(profile)
            self.assertEqual(len(inputs), 1)
            prompt = json.loads(inputs[0].read_text())['prompt']
            self.assertIn(f'{profile.name}-alpha', prompt)
            self.assertIn(f'{profile.name}-beta', prompt)
            other = 'secondary' if profile.name == 'primary' else 'primary'
            self.assertNotIn(f'{other}-alpha', prompt)
            state = learning.learning_state(self.project, profile)
            with closing(sqlite3.connect(state / 'journal.sqlite')) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM learning_batches').fetchone()[0], 1)
                self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'learning_periodic%'").fetchone())
        shared = learning.learning_state(self.project)
        with closing(sqlite3.connect(shared / 'journal.sqlite')) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages WHERE excerpt IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observed_turns WHERE harness='hermes'").fetchone()[0], 0)

    def test_profile_revocation_is_rechecked_before_model_request(self):
        profile, hooks = self.install('revoked')
        (profile / 'pause-model').touch()
        self.turn(hooks, 'one', 'alpha')
        self.turn(hooks, 'two', 'beta')
        self.wait_for((profile / 'model-waiting').is_file, profile)
        state = learning.learning_state(self.project, profile)
        (state / 'enabled').unlink()
        (profile / 'resume-model').touch()
        self.wait_for(lambda: self.batch_state(profile) == ('blocked',), profile)
        self.assertEqual(self.model_requests(profile), [])
        with closing(sqlite3.connect(state / 'journal.sqlite')) as db:
            error, = db.execute('SELECT error FROM learning_batch_items').fetchone()
        self.assertIn('approval changed before model launch', error)

    def test_project_approval_is_rechecked_after_the_approved_runner(self):
        profile, _ = self.install('revoke-project')
        scope = learning_profile.profile_context(self.project, profile)
        config = learning_profile.profile_policy(scope)
        enabled = learning.learning_state(self.project) / 'enabled'

        def check_approval():
            if learning_profile.profile_policy(scope) is None:
                raise PermissionError('project approval revoked')

        options = config['automation']['harnesses']['codex']
        with model_consent(check_approval), self.assertRaisesRegex(PermissionError, 'project approval revoked'):
            with learning_worker.approved_runner(config, 'codex', options):
                self.assertEqual(os.environ['SKILLCRAFT_CODEX_HOME'], options['codex_home'])
                enabled.unlink()

    def test_catalog_uses_the_target_hermes_profile_with_a_codex_runner(self):
        profile, _ = self.install('probe-profile')
        config = learning_profile.profile_policy(learning_profile.profile_context(self.project, profile))
        source = self.project / '.agents/skills/fixture'
        source.mkdir(parents=True)
        (source / 'SKILL.md').write_text('---\nname: fixture\ndescription: Check fixture.\n---\n')
        expected_hash = tree_hash(source)

        def open_catalog(root, harness, models):
            self.assertEqual((root, harness, models), (self.project, 'hermes', {}))
            self.assertEqual(os.environ['SKILLCRAFT_HERMES_HOME'], str(profile))
            return lambda path, **kwargs: {'path': str(path), 'hash': expected_hash, 'enabled': True}

        with patch.object(learning_candidates, 'native_catalog_probe', side_effect=open_catalog):
            probe = learning_batch.approved_catalog_probe(config, config['automation']['harnesses'], source.name)
            result = probe(source, harness='hermes')
        self.assertEqual((result['path'], result['hash']), (str(source), expected_hash))

    def catalog_python(self):
        # The Actions tool cache can have group-writable parents. Use an
        # independently trusted system Python for the stdlib-only fixture.
        for path in dict.fromkeys((sys.executable, '/usr/bin/python3')):
            try:
                return str(learning_candidates._trusted_catalog_executable(path, self.project))
            except (OSError, ValueError):
                continue
        self.fail('No trusted Python available for the isolated catalog test')

    def test_packaged_hermes_bootstrap_is_only_selected_for_loaded_installation(self):
        from plugins.skillcraft.src.hermes import hermes_learning as adapter

        root = self.owner / '.hermes/hermes-agent'
        path = root / 'hermes_bootstrap.py'
        with patch.dict(os.environ, {'SKILLCRAFT_HERMES_PACKAGED': '1',
                                     'SKILLCRAFT_HERMES_PYTHON': sys.executable}), \
                patch.object(adapter.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='{}')) as run:
            for origin in [self.project / 'hermes_bootstrap.py', path]:
                with patch.dict(sys.modules, hermes_bootstrap=SimpleNamespace(__file__=str(origin))):
                    adapter.run_learning(self.owner, 'inventory', self.project)
                    self.assertEqual('SKILLCRAFT_HERMES_PACKAGED' in run.call_args.kwargs['env'], origin == path)
            # Even a selected packaged runtime cannot load a project-local bootstrap.
            root.mkdir(parents=True)
            path.symlink_to(self.project / 'bootstrap.py')
            (self.project / 'bootstrap.py').write_text('# no loader\n')
            os.environ['SKILLCRAFT_HERMES_PYTHON'] = self.catalog_python()
            run.reset_mock()
            with self.assertRaises(RuntimeError):
                learning_candidates._probe_hermes(self.project, self.project / 'fixture')
            run.assert_not_called()

    def test_named_profile_reads_shared_dependencies_without_install_maintenance(self):
        install = self.owner / '.hermes/hermes-agent'
        (install / 'pm').mkdir(parents=True)
        (install / 'hermes_bootstrap.py').write_text('raise RuntimeError("no install maintenance")\n')
        (install / 'pm/environments.py').write_text(
            'from pathlib import Path\nimport os\n'
            'def installs_root(): return Path(os.environ["HERMES_HOME"]).parents[1] / "installs"\n'
            'def committed_venv(app): return installs_root() / "existing"\n'
            'def site_packages(venv): return venv / "site-packages"\n')
        tools = install.parent / 'installs/existing/site-packages/tools'
        tools.mkdir(parents=True)
        (tools / 'skills_tool.py').write_text(
            'import os,json\nfrom pathlib import Path\n'
            'assert Path(os.environ["HERMES_HOME"]).name == "second"\n'
            'target=Path(os.environ["TERMINAL_CWD"]) / ".agents/skills/fixture"\n'
            'def _skill_catalog(): return [{"load_name": "fixture", "path": str(target)}]\n'
            'def skills_list(): return json.dumps({"skills":[{"name":"fixture"}]})\n'
            'def skill_view(name,preprocess): return json.dumps({"success":True,"skill_dir":str(target),'
            '"content":(target/"SKILL.md").read_text()})\n')
        profile = install.parent / 'profiles/second'
        profile.mkdir(parents=True)
        skill = self.project / '.agents/skills/fixture'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('---\nname: fixture\ndescription: Check fixture.\n---\n')
        with patch.dict(os.environ, {'SKILLCRAFT_HERMES_PACKAGED': '1',
                                     'SKILLCRAFT_HERMES_HOME': str(profile),
                                     'SKILLCRAFT_HERMES_PYTHON': self.catalog_python()}):
            probe = learning_candidates.native_catalog_probe(self.project, 'hermes')
            evidence = probe(skill, harness='hermes')
            self.assertEqual(evidence['hash'], tree_hash(skill))
            self.assertTrue(evidence['enabled'])

            helper = install / 'catalog_helper.py'
            helper.write_text('VALUE = 1\n')
            module = tools / 'skills_tool.py'
            module.write_text('import catalog_helper\n' + module.read_text())
            self.assertTrue(probe(skill, harness='hermes')['enabled'])
            for path in (tools.parent, tools, tools / 'skills_tool.py', helper):
                with self.subTest(untrusted=path.name):
                    mode = path.stat().st_mode
                    try:
                        path.chmod(mode | 0o002)
                        with self.assertRaisesRegex(RuntimeError, 'hermes_native_catalog_probe_unavailable'):
                            learning_candidates._probe_hermes(self.project, skill)
                    finally:
                        path.chmod(mode)
            module = tools / 'skills_tool.py'
            moved = module.rename(self.project / 'catalog.py')
            module.symlink_to(moved)
            with self.assertRaisesRegex(RuntimeError, 'hermes_native_catalog_probe_unavailable'):
                learning_candidates._probe_hermes(self.project, skill)

    def test_turn_survives_plugin_reregistration_only_in_its_own_profile(self):
        profile, hooks = self.install('reloaded')
        original = hooks['pre_llm_call'].__self__
        ids = dict(session_id='reload-session', turn_id='reload-turn')
        original.start(**ids, user_message='List distinct owners in the ledger.')
        replacement = type(original)(original.context, lambda: profile)
        self.assertIs(replacement.sessions, original.sessions)
        self.assertIs(replacement.lock, original.lock)
        answer = 'Found two owners.'
        reply = {'role': 'assistant', 'content': answer, 'message_uid': 'after-reload'}
        replacement.finish(**ids, assistant_response=answer, conversation_history=[reply])
        original.finish(**ids, assistant_response=answer, conversation_history=[reply])
        with closing(sqlite3.connect(learning.learning_state(self.project, profile) / 'journal.sqlite')) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observed_turns").fetchone()[0], 1)
        other, _ = self.install('separate')
        self.assertIsNot(type(original)(original.context, lambda: other).sessions, original.sessions)

    def test_inventory_recovers_interrupted_batch_without_a_new_turn(self):
        profile, _ = self.install('recovery')
        config = learning_profile.profile_policy(learning_profile.profile_context(self.project, profile))
        with learning.connection(config) as db:
            learning_batch._ensure_schema(db)
            db.execute("INSERT INTO learning_batches(status,created_at,updated_at,report) "
                       "VALUES('running','2026-01-01','2026-01-01','{}')")
            db.execute("INSERT INTO learning_batch_items(batch_id,ordinal,operation,name,topic,source_table,"
                       "row_ids,status,updated_at) VALUES(1,0,'reflect','task-test','test','observations',"
                       "'[]','running','2026-01-01')")
            db.commit()
        with patch.object(learning, 'wake') as wake:
            learning_profile.wake_profile(self.project, profile, recovery_only=True)
            wake.assert_called_once()
            self.assertEqual(wake.call_args.args[0]['task_profile'], profile)
            # Last item committed but the worker died before closing the batch.
            with learning.connection(config) as db:
                db.execute("UPDATE learning_batch_items SET status='done'")
                db.commit()
            wake.reset_mock()
            learning_profile.wake_profile(self.project, profile, recovery_only=True)
            wake.assert_called_once()
            with learning.connection(config) as db:
                db.execute("UPDATE learning_batches SET status='done'")
                db.commit()
            wake.reset_mock()
            learning_profile.wake_profile(self.project, profile, recovery_only=True)
            wake.assert_not_called()

    def test_shared_approved_editable_defaults_do_not_hide_the_same_profile_skill(self):
        from scripts.learning_editable import DEFAULT_EDITABLE

        source = self.project / '.agents/skills/fixture'
        source.mkdir(parents=True)
        (source / 'SKILL.md').write_text('---\nname: fixture\ndescription: Check fixture.\n---\n')
        profile, _ = self.install('selected-profile')
        config = learning_profile.profile_policy(learning_profile.profile_context(self.project, profile))
        check = learning_profile.require_publication_policy(config)
        check({'kind': 'revision', 'name': 'fixture', 'target_path': str(source)})
        explicit = {'source': '.agents/skills/fixture', 'editable': list(DEFAULT_EDITABLE)}
        local = {'source': explicit['source']}
        self.assertTrue(learning_profile._same_selection(explicit, local))
        for override in ({'editable': []}, {'editable': ['SKILL.md']}, {'source': 'other'}, {'auto_apply': False}):
            self.assertFalse(learning_profile._same_selection(explicit, {**local, **override}))
        self.assertFalse(learning_profile._same_selection({**explicit, 'editable': ['scripts/*']}, local))

    def test_codex_and_profile_publications_share_the_target_slot(self):
        source = self.project / '.agents/skills/fixture'
        source.mkdir(parents=True)
        baseline = '---\nname: fixture\ndescription: Classify synthetic records.\n---\n\nRead the notes.\n'
        (source / 'SKILL.md').write_text(baseline)
        proposed = self.base / source.name
        proposed.mkdir()
        (proposed / 'SKILL.md').write_text(baseline + '\nUse the status field.\n')
        shared = learning.learning_state(self.project)
        profile = learning.learning_state(self.project, self.base / 'test-profile')
        for state in (shared, profile):
            learning_candidates.stage_candidate(
                content_path=proposed, source_path=source, state_dir=state, project_root=self.project,
                name=source.name, kind='revision', candidate_id='same-revision',
            )
        checking, release = Event(), Event()

        def catalog(path, *, harness):
            if harness == 'codex':
                checking.set()
                if not release.wait(5):
                    raise AssertionError('The concurrent publication did not run')
            return {'path': str(path), 'hash': tree_hash(path), 'harness': harness}

        def publish(state, harness):
            return learning_candidates.apply_candidate(
                candidate_id='same-revision', state_dir=state, project_root=self.project,
                publication_state=shared, harness=harness, catalog_probe=catalog,
                basic_review=lambda record, snapshot: {'status': 'passed'},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            codex = pool.submit(publish, shared, 'codex')
            self.assertTrue(checking.wait(5))
            hermes = pool.submit(publish, profile, 'hermes')
            try:
                with self.assertRaises(TimeoutError):
                    hermes.result(timeout=.1)
            finally:
                release.set()
            self.assertEqual(codex.result()['status'], 'applied_checked')
            with self.assertRaisesRegex(ValueError, 'already published'):
                hermes.result()
        self.assertEqual(len(list((shared / 'publication-slots').glob('*.json'))), 1)
        self.assertEqual(tree_hash(source), tree_hash(proposed))
        self.assertEqual(publish(shared, 'codex')['status'], 'applied_checked')
