"""One scheduled, blind comparison on an independently captured text task."""
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import time

from scripts import learning, learning_dispatch, learning_tasks, runtime
from scripts import learning_followup_results as results, learning_followup_samples as samples
from scripts import learning_followup_scoring as scoring
from scripts.compliance import environment_identity
from scripts.harness import model_ref
from scripts.inputs import checking_inputs
from scripts.learning_automation import automation_approval
from scripts.learning_benefit_judge import _judge_text, _protected, instruction_text
from scripts.learning_followup import grant
from scripts.learning_followup_hermes import comparison_profile
from scripts.learning_followup_holdout import protected
from scripts.learning_journal import _digest
from scripts.learning_profile import reflection_harnesses
from scripts.learning_resources import _read
from scripts.learning_scheduler_registry import EnrollmentUnavailable, InspectionStopped, WorkerInspection

_MAX_BYTES = 128_000
_UNAVAILABLE = (EnrollmentUnavailable, InspectionStopped, OSError, sqlite3.Error, TypeError, KeyError, ValueError)


class _Skip(Exception):
    """Report only a fixed category, never an exception message from a runner."""


def _route(reader, config, sample, name):
    client = sample['client']
    harness = 'codex' if client in ('codex_cli', 'codex_desktop') else client
    runner = comparison_profile(reader, config, sample) if harness == 'hermes' else config
    if not runner or name not in config['skills'] or name in config.get('excluded_skills', ()):
        raise _Skip('route_unavailable')
    settings = config['skills'][name]
    if 'linked_target' in settings or _digest(str(learning.skill_source(config, settings))) != sample['source_id']:
        raise _Skip('source_changed')
    models = reflection_harnesses(runner, settings, skill_name=name).get(harness)
    if not models or not models.get('model'):
        raise _Skip('route_unavailable')
    return runner, harness, models, settings.get('timeout', 180)


def _instructions(reader, config, sample, event, request, held):
    if (sample['publication_id'] != _digest(event['event_id']) or event['after_hash'] != sample['version']
            or event['before_hash'] != sample['previous_version']):
        raise _Skip('source_changed')
    name = re.escape(event['name'])
    if re.search(rf'(?:\$|\b(?:use|using|skill|apply|используй|примени|навык)\s+(?:the\s+)?){name}\b'
                 rf'|\b{name}\s+(?:skill|навык)\b', request, re.I):
        raise _Skip('explicit_skill')
    guard = learning_tasks.catalog_guard(config)
    sampled = protected(reader)
    versions = {'published': 'after'}
    if sample['previous_version']:
        versions['previous_skill'] = 'before'
    arms = {'without_skill': None}
    excerpts = set()
    for arm, side in versions.items():
        reader.check()
        path = Path(event[side + '_path'])
        text = instruction_text(path, event[side + '_hash'], guard, held, recheck=reader.check)
        if not text or '[redacted]' in text or (sampled and sampled(None, None, [text])):
            raise _Skip('protected_instructions')
        body = re.sub(r'\A---\r?\n.*?\r?\n---(?:\r?\n|$)', '', text, count=1, flags=re.S).strip()
        # A solver can repeat an instruction as part of its answer. Check
        # both versions, including individual steps with changed punctuation.
        if body:
            excerpts.add(body)
        lines = text.splitlines()
        sentences = re.split(r'(?<=[.!?;])\s+|\n\s*\n', body)
        steps = re.split(r'(?<=[.!?;])\s+|\n+', text)
        excerpts.update(s for s in (*lines, *sentences, *steps) if len(re.findall(r'\w+', s)) > 1)
        arms[arm] = text
    quoted = _protected([{'id': 'instruction', 'prompt': text} for text in excerpts])
    if quoted(request):
        raise _Skip('quoted_instructions')
    return arms, quoted


def _bind(db, reader, config, sample, event, *, approved, unchanged, reload_config):
    """Freeze the task and route. Recheck live evidence again after any admission wait."""
    identity = sample['grant_id']
    name = event['name']
    held = samples._protected_examples(config, reader)
    request = samples.request(reader, config, sample, held)
    if not request:
        raise _Skip('unavailable_or_protected')
    runner, harness, models, timeout = _route(reader, config, sample, name)
    arms, quoted = _instructions(reader, config, sample, event, request, held)
    problems = scoring.problems(request, arms, harness)
    sizes = [len(prompt.encode()) for prompt, _ in problems.values()]
    if max(sizes) > _MAX_BYTES:
        raise _Skip('over_input_limit')
    reader.check_dependencies()

    def check():
        try:
            fresh = WorkerInspection(db, approved)
            fresh.check()
            current = reload_config()
            if grant(current) != identity or not unchanged():
                raise InspectionStopped
            with checking_inputs(fresh.check):
                if (automation_approval(current, recheck=fresh.check) != current['automation_inputs']
                        or not learning.approval_still_current(current, learning.require_model_approval(current),
                                                               recheck=fresh.check)):
                    raise InspectionStopped
                revision = fresh.execute('PRAGMA data_version').fetchone()[0]
                if (not any(dict(s) == sample for s in samples.pending(fresh, identity))
                        or samples.request(fresh, current, sample) != request
                        or _route(fresh, current, sample, name)[1:] != (harness, models, timeout)):
                    raise InspectionStopped
                fresh.require_at_commit(lambda: fresh.execute('PRAGMA data_version').fetchone()[0] == revision)
                fresh.require_at_commit(unchanged)
                fresh.check_dependencies()
                return fresh
        except (_Skip, *_UNAVAILABLE):
            raise runtime.ModelLaunchDenied('Follow-up comparison no longer approved') from None

    return {'request': request, 'runner': runner, 'harness': harness, 'models': models, 'name': name,
            'problems': problems, 'timeout': timeout, 'held': held, 'quoted': quoted, 'check': check,
            'protocol': scoring.protocol(harness, models, timeout), 'ceiling': sum(sizes) + _MAX_BYTES}


def _receipt(run, trial, model, sessions, environments, judging):
    harness = trial['harness']
    sid = run.get('thread_id' if harness == 'codex' else 'session_id')
    env = run['environment']
    if (run['harness'] != harness or run['model'] != model_ref(model, harness)
            or not isinstance(sid, str) or not sid or sid in sessions
            or env['controlled'] is not True or run['profile']['controlled'] is not True
            or not env['server_version'] or not env['configuration_fingerprint']
            or env.get('candidate') or run.get('installed_hash') or run.get('attached') or run.get('triggered')
            or harness == 'codex' and env.get('isolated_dynamic_tools') is not True):
        raise _Skip('unconfirmed_environment')
    sessions.add(sid)
    identity = environment_identity(run)
    if harness == 'hermes':
        # The runner reports distinct IDs. A text-only arm needs one
        # identifiable respondent, even if a provider retried the request.
        served = run.get('response_models')
        if (not isinstance(served, list) or len(served) != 1 or run.get('partial_response_models')
                or not isinstance(served[0], str) or not served[0].strip()):
            raise _Skip('unconfirmed_environment')
        identity['response_model'] = served[0]
    environment = _digest(identity)
    if not judging and environments and environment != environments[0]:
        raise _Skip('environment_changed')
    environments.append(environment)


def _unique(items):
    values = dict(items)
    if len(values) != len(items):
        raise _Skip('invalid_response')
    return values


def _invoke(trial, arm, message, usage, sessions, environments):
    from scripts.learning_worker import approved_runner

    prompt, schema = message
    length = len(prompt.encode())
    if length > _MAX_BYTES:
        raise _Skip('over_input_limit')
    judging = arm == 'judge'
    harness, models = trial['harness'], trial['models']
    model = (models.get('judge_model') if judging else None) or models['model']
    trial['check']()
    # Keep local gateway socket paths short. Remove the response and execution
    # workspace together before the next arm starts.
    with TemporaryDirectory(prefix='sc-') as name:
        root = Path(name).resolve()
        folder = root / 'result'
        with approved_runner(trial['runner'], harness, models, skill_name=trial['name']):
            runtime.require_model_consent()
            start = time.monotonic()
            usage[arm] = {'input_bytes': length}
            try:
                run = runtime.run_model(prompt, folder, model, harness=harness, mode='judge', text_only=True,
                                        skill_id=trial['name'], isolated_judge=judging, output_schema=schema,
                                        timeout=trial['timeout'], retry_transient=False, execution_root=root / 'work')
            except (runtime.ModelLaunchDenied, learning_dispatch.Deferred) as error:
                if not error.previous_attempts:
                    usage.pop(arm)
                raise
            if run.get('status') != 'completed' and learning_dispatch.prepared(folder, run.get('run_id'), state=root):
                usage.pop(arm)
                raise _Skip('unavailable')
            usage[arm]['elapsed_ms'] = round((time.monotonic() - start) * 1000)
            executor = _read(folder / 'usage.json', root).get('executor')
            if isinstance(executor, dict):
                total, cost = executor.get('total_tokens'), executor.get('cost')
                if type(total) is int and 0 <= total < 2**63:
                    usage[arm]['tokens'] = total
                if type(cost) in (float, int) and 0 <= cost < 2**63:
                    usage[arm]['cost_usd'] = cost
            if run.get('status') != 'completed':
                raise _Skip('timeout' if run.get('status') in ('timeout', 'timed_out') else 'failed')
            _receipt(run, trial, model, sessions, environments, judging)
            raw, _ = learning.read_regular(folder / 'response.txt', max_bytes=_MAX_BYTES, missing_ok=False)
            if sha256(raw).hexdigest() != run['evidence_hashes']['response.txt']:
                raise _Skip('invalid_response')
            reply = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
            if not isinstance(reply, dict):
                raise _Skip('invalid_response')
            if judging:
                return reply
            answer = reply.get('answer')
            if (set(reply) != {'answer'} or not isinstance(answer, str) or not answer.strip()
                    or '[redacted]' in answer or _judge_text(answer, trial['held']) != answer.strip()
                    or trial['quoted'](answer)):
                raise _Skip('unusable_answer')
            return answer


def _run(db, sample, trial):
    usage, sessions, environments = {}, set(), []
    grades = None
    try:
        with runtime.model_consent(trial['check']):
            answers = {arm: _invoke(trial, arm, trial['problems'][arm], usage, sessions, environments)
                       for arm in scoring.shuffled(trial['problems'])}
            key, question = scoring.blind(trial['request'], answers, trial['harness'])
            reply = _invoke(trial, 'judge', question, usage, sessions, environments)
            grades = scoring.verdicts(reply, key, answers)
            state = ('matched' if grades['published'] != 'unknown'
                     and any(v != 'unknown' for k, v in grades.items() if k != 'published') else 'abstained')
    except _Skip as stop:
        state = str(stop)
    except learning_dispatch.Deferred:
        state = 'interrupted' if usage else 'deferred'
    except (runtime.ModelLaunchDenied, InspectionStopped):
        state = 'discarded' if usage else 'deferred'
    except (RuntimeError, *_UNAVAILABLE):
        state = 'invalid'
    protocol = _digest(trial['protocol'], environments[0], environments[-1]) if grades else trial['protocol']
    if grades and trial['harness'] == 'hermes':
        protocol = scoring.HERMES_PROTOCOL + protocol
    return results.finish(db, sample, state, usage, grades, trial['check'], protocol)


def run_pending(config, db, events, *, approved, unchanged, reload_config):
    """Only invoked after the due worker has refreshed authoritative publications and selection."""
    identity = grant(config)
    if not identity or learning_dispatch.current() is None or db.in_transaction:
        return 'disabled'
    results.recover(db)
    for row in samples.pending(WorkerInspection(db, approved), identity):
        sample = dict(row)
        if sample['status'] != 'ready':
            continue
        reader = WorkerInspection(db, approved)
        try:
            if not unchanged():
                return 'deferred'
            with checking_inputs(reader.check):
                trial = _bind(db, reader, config, sample, events[sample['source_id']],
                              approved=approved, unchanged=unchanged, reload_config=reload_config)
        except _Skip as stop:
            with db:
                db.execute("UPDATE followup_samples SET status='excluded',reason=? WHERE attempt=? AND status='ready'",
                           (str(stop), sample['attempt']))
            continue
        state = results.claim(db, sample, trial['protocol'], trial['ceiling'], trial['check'])
        if state == 'running':
            return _run(db, sample, trial)
        if state != 'seen':
            return state
    return 'idle'
