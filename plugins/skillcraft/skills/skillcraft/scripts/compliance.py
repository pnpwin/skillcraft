"""Hash-bound Agent Skills and harness compatibility checks, separate from task grading."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.quick_validate import REVISION, EXIT_CODES, validate_standard
from scripts.inputs import recheck_input
from scripts.utils import ROOT, EXCLUDED, digest, read_json, write_json
from scripts.harness import HARNESSES, runtime_harness

STATUSES = {'PASS', 'FAIL', 'NOT_RUN', 'ERROR'}
SHARED_RUNNER_FILES = [
    'scripts/runtime.py', 'scripts/utils.py', 'scripts/compliance.py',
    'scripts/inputs.py', 'scripts/cli_state.py', 'scripts/evidence.py',
    'scripts/preparation.py', 'scripts/harness.py', 'scripts/learning_dispatch.py',
    'scripts/learning_priority.py', 'scripts/learning_capacity.py', 'scripts/learning_capacity_signals.py',
]
HARNESS_RUNNER_FILES = {
    'opencode': ['scripts/scheduler_opencode.py'] + [f'scripts/opencode-runner/{path}' for path in (
        'src/main.ts', 'src/connection.ts', 'src/events.ts', 'src/dispatch.ts',
        'package-lock.json', 'scheduler-integrity.json')],
    'codex': ['scripts/codex_runner.py', 'scripts/runner_dispatch.py'],
    'hermes': ['scripts/hermes_runner.py', 'scripts/hermes_worker.py', 'scripts/runner_dispatch.py'],
}


def skill_hash(skill):
    """Identity of the execution projection, identical to copy_tree(skill=True).

    Root tests/evals are evaluation inputs, never executable skill resources.
    Runtime dependencies/caches are installed separately and not skill artifacts.
    """
    root = Path(skill)
    if root.is_symlink() or not root.is_dir():
        raise ValueError('Skill must be a directory, not a symlink')
    files = []
    for directory, dirs, names in os.walk(root):
        rel = Path(directory).relative_to(root)
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED and not (rel == Path('.') and d in {'evals', 'tests'}))
        for name in dirs + names:
            p = Path(directory) / name
            if p.is_symlink():
                raise ValueError('Symlinks are not permitted in skill artifacts')
        files.extend(Path(directory) / n for n in names if n not in EXCLUDED and not n.endswith('.pyc'))
    h = hashlib.sha256()
    for p in sorted(files):
        recheck_input()
        h.update(p.relative_to(root).as_posix().encode() + b'\0' + p.read_bytes() + b'\0')
    return h.hexdigest()


def runner_hash(harness='opencode'):
    if harness not in HARNESSES:
        raise ValueError(f'Unknown harness: {harness}')
    h = hashlib.sha256()
    files = SHARED_RUNNER_FILES + HARNESS_RUNNER_FILES[harness]
    if harness == 'opencode':
        from scripts.scheduler_opencode import BUNDLE, NODE_RECEIPT, is_snapshot

        runner = ROOT / 'scripts/opencode-runner'
        if is_snapshot(runner) and (runner / BUNDLE).is_file():
            files.extend(f'scripts/opencode-runner/{name}' for name in (BUNDLE, NODE_RECEIPT))
    for name in files:
        h.update(name.encode() + b'\0' + (ROOT / name).read_bytes() + b'\0')
    return h.hexdigest()


def result(status, code=None, message=None, **extra):
    return {'status': status, 'issues': [{'code': code, 'message': message}] if code else [], 'evidence': [], **extra}


def require_standard(skill):
    recheck_input()
    check = validate_standard(skill)
    if check['status'] != 'PASS':
        raise ValueError('Agent Skills: ' + check['status'] + '; ' + '; '.join(i['field'] + ': ' + i['message'] for i in check['issues']))
    return check


def environment_identity(run):
    e = run['environment']
    return {k: e[k] for k in ['server_version', 'background', 'plugins', 'configuration_fingerprint', 'controlled']} | {
        'profile': run['profile'], 'model': run['model'], 'runner_hash': run['runner_hash']}


def run_harness(run, explicit=None):
    persisted = run.get('harness', 'opencode')
    if persisted not in HARNESSES:
        raise ValueError('Unknown harness in run evidence')
    if explicit is not None and explicit not in HARNESSES:
        raise ValueError(f'Unknown harness: {explicit}')
    if explicit is not None and persisted != explicit:
        raise ValueError('Requested harness does not match persisted run harness')
    return explicit or persisted


def checked_run(path, skill, *, probe=False, harness=None):
    """Recompute evidence hashes; an old or partially written record is not PASS."""
    path = Path(path)
    run = read_json(path / 'run.json')
    try:
        selected = run_harness(run, harness)
    except ValueError as error:
        return result('FAIL', 'harness_mismatch', str(error)), run
    if 'runner_hash' not in run or 'evidence_hashes' not in run:
        return result('NOT_RUN', 'legacy_evidence', 'Run predates hash-bound compatibility evidence'), run
    if run['runner_hash'] != runner_hash(selected):
        return result('FAIL', 'runner_changed', 'Runner contract changed; rerun compatibility'), run
    required = {'request.json', 'profile.json', 'profile-source.json', 'messages.json', 'response.txt', 'environment.json'}
    if selected == 'hermes':
        required.update({'hermes-proof.json', 'hermes-requests.json', 'events.jsonl'})
    if not required.issubset(run['evidence_hashes']):
        return result('ERROR', 'incomplete_evidence', 'Required execution evidence is missing'), run
    for name in required:
        if digest(path / name) != run['evidence_hashes'][name]:
            return result('ERROR', 'corrupt_evidence', 'Execution evidence hash mismatch'), run
    optional_evidence = ['evidence/manifest.json', 'cli-state.json', 'input-manifest.json', 'preparation.json']
    if selected == 'codex':
        optional_evidence.append('codex_attachment.json')
    for name in optional_evidence:
        if name in run['evidence_hashes'] and digest(path / name) != run['evidence_hashes'][name]:
            return result('ERROR', 'corrupt_evidence', 'Derived evidence hash mismatch'), run
    if 'evidence/manifest.json' in run['evidence_hashes']:
        from scripts.evidence import verify_evidence
        verify_evidence(path)
    request = read_json(path / 'request.json')
    profile = read_json(path / 'profile.json')
    environment = read_json(path / 'environment.json')
    environment.pop('version', None)
    if environment != run['environment']:
        return result('ERROR', 'environment_evidence_mismatch', 'Stored environment and run disagree'), run
    if profile != run['profile'] or request['model'] != run['model'] or request['run_id'] != run['run_id']:
        return result('ERROR', 'provenance_mismatch', 'Request, profile and run identities disagree'), run
    if request.get('harness', 'opencode') != selected:
        return result('ERROR', 'provenance_mismatch', 'Request and run harness identities disagree'), run
    if request.get('operation', 'run') != ('probe' if probe else 'run'):
        return result('NOT_RUN', 'wrong_operation', 'This evidence is not the required execution/probe'), run
    if run['status'] != 'completed':
        return result('ERROR', 'execution_error', 'Runtime did not complete', execution_status=run['status']), run
    if run['installed_hash'] != skill_hash(skill):
        return result('FAIL', 'artifact_changed', 'Evidence belongs to a different skill snapshot'), run
    installed = Path(request['skill_path'])
    candidate = run['environment']['candidate']
    if selected == 'hermes':
        if digest(Path(skill) / 'SKILL.md') != request['skill_sha256']:
            return result('FAIL', 'artifact_changed', 'Skill contents do not match the preload evidence'), run
    elif skill_hash(installed.parent) != run['installed_hash'] or digest(installed) != request['skill_sha256']:
        return result('FAIL', 'installed_changed', 'Installed snapshot no longer matches the evidence'), run
    if (candidate['id'] != Path(skill).resolve().name or candidate['id'] != request['skill_id']
            or Path(candidate['path']) != installed):
        return result('FAIL', 'discovery_mismatch', 'Registry identity/path does not match the candidate'), run
    version = environment.get('server_version')
    if not isinstance(version, str) or not version.strip():
        return result('ERROR', 'runtime_version', f'Missing observed {selected} version'), run
    if not probe:
        if request['mode'] != 'quality' or not request.get('attach_skill'):
            return result('NOT_RUN', 'execution_required', 'Natural-trigger/preflight evidence alone does not prove representative execution'), run
        if not run.get('attached'):
            return result('ERROR', 'attachment_missing', 'Runner did not verify native attachment'), run
        if selected == 'opencode':
            messages = read_json(path / 'messages.json')
            if not any(m.get('type') == 'user' and m.get('id') == run.get('prompt_id')
                       and any(s.get('id') == request['skill_id'] for s in m.get('skills', [])) for m in messages):
                return result('ERROR', 'attachment_missing', 'Native attachment is absent from durable messages'), run
        elif selected == 'hermes':
            from scripts.hermes_runner import verify_saved_run
            try:
                verify_saved_run(path, run)
            except (ValueError, OSError, KeyError, TypeError) as error:
                return result('ERROR', 'hermes_proof', str(error)), run
        else:
            if 'codex_attachment.json' not in run['evidence_hashes']:
                return result('ERROR', 'incomplete_attachment_evidence', 'Codex attachment proof is missing'), run
            proof = read_json(path / 'codex_attachment.json')
            skill_proof = proof.get('skill', {})
            if (proof.get('confirmed') is not True
                    or proof.get('evidence_kind') != 'explicit_input_and_durable_user_item'
                    or not isinstance(proof.get('user_message_id'), str)
                    or not proof['user_message_id']
                    or not run.get('thread_id') or proof.get('thread_id') != run['thread_id']
                    or not run.get('turn_id') or proof.get('turn_id') != run['turn_id']
                    or skill_proof.get('name') != request['skill_id']
                    or Path(skill_proof.get('path', '')) != Path(request['skill_path'])
                    or skill_proof.get('sha256') != request['skill_sha256']):
                return result('ERROR', 'attachment_missing', 'Explicit Codex skill attachment is not durably proven'), run
    identity = environment_identity(run)
    scope = {'opencode': 'Discovery, native attachment and completed representative execution',
             'codex': 'Explicit Codex skill input, durable user item and completed representative execution',
             'hermes': 'Isolated catalog, verified native skill preload and completed file execution'}
    return result('PASS', evidence=[str(path / 'run.json')], environment=identity,
                  scope=scope[selected],
                  harness=selected), run


def assess(skill, run_dir=None, *, probe_dir=None, require_fresh=False, harness=None):
    harness = runtime_harness(harness)
    recheck_input()
    standard = validate_standard(skill)
    runtime = result('NOT_RUN', 'no_execution', 'No compatibility execution supplied')
    selected = harness if harness in HARNESSES else 'opencode'
    artifact_hash = None
    try:
        artifact_hash = skill_hash(skill)
        if run_dir:
            runtime, run = checked_run(run_dir, skill, harness=harness)
            try:
                selected = run_harness(run, harness)
            except ValueError:
                persisted = run.get('harness')
                if harness is None and persisted in HARNESSES:
                    selected = persisted
            if runtime['status'] == 'PASS' and require_fresh:
                if not probe_dir:
                    runtime = result('NOT_RUN', 'no_current_environment', 'Current environment has not been checked')
                else:
                    fresh, probe = checked_run(probe_dir, skill, probe=True, harness=selected)
                    if fresh['status'] != 'PASS':
                        runtime = fresh
                    elif environment_identity(run) != environment_identity(probe):
                        runtime = result('FAIL', 'environment_changed', 'Runtime/profile/model environment differs from execution evidence', harness=selected)
                    else:
                        runtime['evidence'] += fresh['evidence']
                        runtime['current_environment_verified'] = True
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        runtime = result('ERROR', 'evidence_error', 'Cannot verify artifact/evidence', error_type=type(error).__name__)
    return {'schema_version': 1, 'skill_hash': artifact_hash,
            'contract': {'agent_skills_revision': REVISION},
            'agent_skills': standard,
            'opencode': runtime if selected == 'opencode' else result('NOT_RUN', 'not_selected', 'OpenCode was not selected'),
            'codex': runtime if selected == 'codex' else result('NOT_RUN', 'not_selected', 'Codex was not selected'),
            'hermes': runtime if selected == 'hermes' else result('NOT_RUN', 'not_selected', 'Hermes was not selected'),
            'selected_runtime': selected,
            'accepted': standard['status'] == runtime['status'] == 'PASS',
            'recommendations': standard.get('recommendations', [])}


def acceptance_exit(check):
    runtime_key = check.get('selected_runtime', 'opencode')
    statuses = [check[k]['status'] for k in ['agent_skills', runtime_key]]
    if check.get('accepted') and statuses == ['PASS', 'PASS']:
        return 0
    for status in ['ERROR', 'FAIL', 'NOT_RUN']:
        if status in statuses:
            return EXIT_CODES[status]
    return 3


def accept_current(skill, run_dir, workspace, *, harness=None):
    """Refresh only preflight/environment; representative execution is retained."""
    workspace = Path(workspace).resolve()
    workspace.mkdir(parents=True, exist_ok=False)
    check = assess(skill, run_dir, harness=harness)
    if check['accepted'] and check['selected_runtime'] == 'hermes':
        check['hermes'] = result('NOT_RUN', 'fresh_pair_required', 'Refresh Hermes with a new file-quality pair', harness='hermes')
        check['accepted'] = False
    if check['accepted']:
        from scripts.runtime import run_model
        try:
            run = read_json(Path(run_dir) / 'run.json')
            custom = read_json(Path(run_dir) / 'profile-source.json')
            profile = None
            if custom is not None:
                profile = workspace / 'profile.json'
                write_json(profile, custom)
            selected = check['selected_runtime']
            model = run['model']
            if selected == 'opencode':
                model_id = model['providerID'] + '/' + model['id'] + ('#' + model['variant'] if model.get('variant') else '')
            else:
                model_id = model.get('id', model.get('model')) + ('#' + model['effort'] if model.get('effort') else '')
            run_model('', workspace / 'probe', model_id, skill=skill, attach=False, harness=selected,
                      timeout=60, profile=profile, operation='probe')
            check = assess(skill, run_dir, probe_dir=workspace / 'probe', require_fresh=True, harness=selected)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            key = check.get('selected_runtime', harness or 'opencode')
            check[key] = result('ERROR', 'refresh_error', 'Environment refresh could not complete', error_type=type(error).__name__, harness=key)
            check['accepted'] = False
    write_json(workspace / 'compliance.json', check)
    return check


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('skill', type=Path)
    parser.add_argument('--run', type=Path, help='Completed representative native-attachment execution directory')
    parser.add_argument('--harness', choices=sorted(HARNESSES), help='Harness to check; otherwise read from run.json')
    parser.add_argument('--workspace', type=Path, required=True, help='New directory for fresh environment probe and acceptance evidence')
    args = parser.parse_args()
    check = accept_current(args.skill, args.run, args.workspace, harness=args.harness)
    print(json.dumps(check, ensure_ascii=False, indent=2))
    return acceptance_exit(check)


if __name__ == '__main__':
    sys.exit(main())
