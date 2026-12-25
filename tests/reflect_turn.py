"""Manual native foreground check. See macos_scheduler.md for the two release signals."""
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from unittest.mock import patch
import uuid


def mark(directory, name, **data):
    tmp = directory / (name + '.tmp')
    tmp.write_text(json.dumps(dict(ns=time.monotonic_ns(), **data)))
    tmp.replace(directory / (name + '.json'))


def wait(signal):
    deadline = time.monotonic() + 120
    while not signal.is_file():
        if time.monotonic() >= deadline:
            raise TimeoutError(signal.name)
        time.sleep(0.05)


def snapshot(state):
    journal = (state / 'journal.sqlite').as_uri() + '?mode=ro'
    with closing(sqlite3.connect(journal, uri=True)) as db:
        return db.execute("""SELECT (SELECT COUNT(*) FROM request_starts), COUNT(*)
            FROM messages u JOIN messages a USING(harness, session, turn)
            WHERE u.role='user' AND a.role='assistant' AND u.session!='fixture'""").fetchone()


def respond(run, state, output, number, route, signal):
    if not signal.startswith('--learning-dispatch-fd=') or number not in ('1', '2'):
        raise ValueError('Expected a local Reflect request')
    if (not run.resolve().is_relative_to('/private/tmp') or not state.resolve().is_relative_to(run.resolve().parent)
            or not output.resolve().is_relative_to(state.resolve())):
        raise ValueError('Expected disposable request paths')
    fd = int(signal.removeprefix('--learning-dispatch-fd='))
    with os.fdopen(fd, 'r+b', buffering=0) as channel:
        channel.write(b'?' + route.encode() + b'\n')
        if channel.read(1) != b'+':
            raise RuntimeError('No grant')
    request = json.loads((output / 'request.json').read_bytes())
    active, matched = snapshot(state)
    mark(run, 'sent' + number, active=active, matched_terminal=matched,
         run=request['run_id'], lesson=request['lesson_id'])
    start = time.monotonic_ns() // 1_000_000
    if number == '1':
        wait(run / 'return-first')
    schema = request['output_schema']['properties']
    answer = {k: [] if v['type'] == 'array' else '' for k, v in schema.items()}
    answer.update(decision='skip', reason=f'No reusable change in fixture {number}.')
    (output / 'response.txt').write_text(json.dumps(answer))
    timing = dict(clock='monotonic', start_ms=start, end_ms=time.monotonic_ns() // 1_000_000)
    if route:
        timing['provider_digest'] = route
    (output / 'timing.json').write_text(json.dumps({'request': timing}))
    mark(run, 'answered' + number)


def check(skill, project, run, client, pairing):
    home = Path.home().resolve()
    root = run.parent
    if (root == Path('/private/tmp') or not root.is_relative_to('/private/tmp')
            or not all(p.is_relative_to(root) for p in (skill, project, home)) or any(run.iterdir())):
        raise ValueError('Use a fresh disposable tree and an empty signal directory')
    for name in ('CODEX_HOME', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'TMPDIR'):
        if name in os.environ and not Path(os.environ[name]).resolve().is_relative_to(root):
            raise ValueError(f'Use a disposable {name} under the test root')
    if client not in ('opencode', 'hermes', 'cli', 'desktop') or pairing not in ('same', 'independent'):
        raise ValueError('Check the client and provider pairing')
    profile = Path(os.environ['HERMES_HOME']).resolve() if client == 'hermes' else None
    if profile and not profile.is_relative_to(home):
        raise ValueError('Use a disposable Hermes profile')
    sys.path.insert(0, str(skill))
    from scripts import learning, learning_after_turn, learning_dispatch as dispatch, learning_observations as obs
    from scripts import learning_timing_store as store, learning_worker, runtime
    from scripts.compliance import runner_hash
    from scripts.utils import digest, write_json

    config = learning.config_for(project, hermes_home=profile)
    state = config['state']
    policy = config['automation']
    if (not state.resolve().is_relative_to(home) or config.get('automation_needs_approval')
            or any(config['learning_permissions'][k] for k in ('publication', 'comparison'))
            or policy['auto_apply'] or policy['ab_before_apply'] or policy['scheduler']['enabled']):
        raise ValueError('Check the test home and the approved Learning settings')
    source = 'codex' if client in ('cli', 'desktop') else client
    provider = 'custom' if client == 'hermes' else 'fixture'
    background = provider if pairing == 'same' else 'independent'
    calls = []
    report = dispatch.Worker.report

    def observe(worker, reason, elapsed=None):
        report(worker, reason, elapsed)
        if reason in ('foreground_active', 'resumed'):
            mark(run, reason, active=snapshot(state)[0])

    def model_call(prompt, output, model, *, mode, lesson_id, harness, output_schema, text_only, **options):
        runtime.require_model_consent()
        assert dispatch.current() and harness == source and mode == 'optimizer' and text_only
        assert output.name == 'reflector' and len(calls) < 2 and lesson_id not in calls
        ref = runtime.model_ref(model, harness)
        if harness != 'codex':
            assert ref.get('provider', ref.get('providerID')) == background
        calls.append(lesson_id)
        number = str(len(calls))
        info = dict(run_id=uuid.uuid4().hex, harness=harness, mode=mode, model=ref)
        request = dict(**info, prompt=prompt, operation='run', output=str(output), lesson_id=lesson_id,
                       output_schema=output_schema, admission_required=True, text_only=True)
        dispatch.start_preparation(output, info['run_id'])
        write_json(output / 'request.pending.json', request)
        route = store._tag('provider', background) if harness == 'codex' else ''
        cmd = [sys.executable, '-IB', str(Path(__file__).resolve()), 'respond', str(run), str(state),
               str(output), number, route]
        proc, error, grants = dispatch.run(cmd, request, output, model, cwd=project, env=None, timeout=140)
        if proc.returncode or grants != 1:
            raise RuntimeError((proc.returncode, grants, error[-450:]))
        result = {**info, 'status': 'completed', 'runner_hash': runner_hash(harness),
                  'prompt_id' if harness == 'opencode' else 'turn_id': 'synthetic-' + number,
                  'evidence_hashes': {k: digest(output / k) for k in ('request.json', 'response.txt', 'timing.json')}}
        write_json(output / 'run.json', result)
        return result

    def work(lock):
        fd = os.dup(lock.fileno())
        result = (learning_worker.work_profile(project, profile, fd) if profile
                  else learning_worker.work(config, lock_fd=fd))
        items = [(i['operation'], i['status'], (i.get('result') or {}).get('status')) for i in result.get('items', [])]
        return dict(status=result['status'], items=items, calls=len(calls))

    with learning.connection(config) as db:
        if db.execute('SELECT 1 FROM messages LIMIT 1').fetchone():
            raise ValueError('Expected an empty journal')
        db.executescript(obs.SCHEMA)
        learning_after_turn.ensure_schema(db)
        for turn, prompt, answer in [('1', 'Convert quarterly inventory to a table', 'Three crates in stock.'),
                                     ('2', 'Write a rhyming poem about elephants', 'A grey ear flaps gently near.')]:
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings,case_key,excerpt) "
                       "VALUES(?,'fixture',?,'user','{}',?,?)",
                       (source, turn, learning.prompt_key(prompt), obs.retained_text(prompt)))
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings,excerpt) "
                       "VALUES(?,'fixture',?,'assistant','{}',?)", (source, turn, obs.retained_text(answer)))
            obs.save_completed_turn(db, source, 'fixture', turn, answer, {}, [])

    mark(run, 'where', state=str(state), python=sys.version.split()[0],
         provider=store._tag('provider', provider), bg=store._tag('provider', background))
    with (learning.private_worker_file(state / 'worker.lock') as lock,
          patch.object(dispatch.Worker, 'report', observe), patch.object(runtime, '_run_once', model_call)):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        first = work(lock)
        assert first['status'] == 'done' and first['items'] == [('reflect', 'done', 'nothing_to_save')] * 2, first
        mark(run, 'settled', **first)
        wait(run / 'recheck')
        second = work(lock)
        assert second['status'] == 'not_due' and len(calls) == 2, second
        mark(run, 'idle', **second)


if __name__ == '__main__':
    if not __debug__ or not sys.flags.isolated:
        raise SystemExit('Run with python3 -IB and assertions enabled')
    if sys.argv[1] == 'respond':
        respond(*map(Path, sys.argv[2:5]), *sys.argv[5:])
    else:
        check(*(Path(arg).resolve(strict=True) for arg in sys.argv[1:4]), *sys.argv[4:])
