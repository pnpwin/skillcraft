"""Owner-approved behavior checks for publishing a Reflect hypothesis."""
from hashlib import sha256
import json
from pathlib import Path


def allowed(config, topic, name, *, kind):
    """The owner can opt in for the matching skill in its approved holdout file."""
    policy = config.get('automation') or {}
    operation = 'create' if kind == 'new' else 'improve'
    if (topic != name or name in config.get('excluded_skills', ())
            or config.get('automation_needs_approval') or config.get('managed_defaults')
            or not all(policy.get(flag) is True for flag in ('auto_apply', 'reflect', operation))):
        return False
    return bool(_approved_holdout(config, topic).get('experience_auto_apply') is True)


def _approved_holdout(config, topic):
    from scripts.learning import local_path

    pair = (config.get('automation_inputs') or {}).get('cases', {}).get(topic, {})
    if not (pair.get('train') and pair.get('holdout')):
        return {}
    try:
        holdout = pair['holdout']
        data = local_path(config['root'], holdout['path']).read_bytes()
        if sha256(data).hexdigest() != holdout['sha256']:
            return {}
        document = json.loads(data)
        return document if isinstance(document, dict) else {}
    except (OSError, KeyError, TypeError, ValueError):
        return {}


def resolved_conflicts(config, topic):
    """Return exact journal hashes explicitly resolved by the scope owner."""
    document = _approved_holdout(config, topic)
    if document.get('experience_auto_apply') is not True:
        return frozenset()
    resolutions = document.get('experience_resolved_conflicts')
    if not isinstance(resolutions, dict):
        return frozenset()
    return frozenset(key for key, reason in resolutions.items() if isinstance(reason, str) and reason.strip())


def receipt(config, candidate, harnesses, db):
    """Bind the scheduled behavior result to the approved policy and exact tree."""
    from scripts.learning import config_for
    from scripts.learning_automation import automation_approval
    from scripts.learning_experience import episode_sources
    from scripts.learning_experience_evidence import episodes
    from scripts.learning_reflection import _publication_conflict
    from scripts.utils import read_json

    current = config_for(config['root'], trusted_internal=True)
    lesson = candidate.get('lesson') or {}
    if (not current or current['fingerprint'] != config['fingerprint']
            or current.get('automation_inputs') != config.get('automation_inputs')
            or automation_approval(current) != current.get('automation_inputs')
            or not allowed(current, lesson.get('topic'), candidate['name'], kind=candidate['kind'])):
        raise ValueError('Experience publication policy changed or is missing')
    if reason := _publication_conflict(db, current, {**lesson, 'name': candidate['name']}, experience=True):
        raise ValueError(reason)
    if not isinstance(lesson.get('source_ids'), list) or not lesson['source_ids']:
        raise ValueError('Experience publication has no source evidence')
    ids = set(lesson['source_ids'])
    source_name = candidate['name'] if candidate['kind'] == 'revision' else None
    cohort = episodes(db, current, source_ids=ids).get((lesson['topic'], source_name, candidate['source_hash']), [])
    groups = {}
    for episode in cohort:
        groups.setdefault(episode['family'], []).append(episode)
    if not any(len({item['group'] for item in group}) >= 2
               and set().union(*(episode_sources(item) for item in group)) == ids for group in groups.values()):
        raise ValueError('The verified independent experience evidence changed before publication')
    proof = candidate.get('verification') or {}
    if proof.get('trusted_pass') is not True:
        raise ValueError('Experience publication needs a verified behavior result')
    workspace = Path(proof['workspace'])
    attempt = workspace.parent
    if not attempt.resolve().is_relative_to((config['state'] / 'batches').resolve()):
        raise ValueError('Experience verification must come from the scheduled worker')
    path = attempt / 'publication-intent.json'
    if path.is_symlink() or not path.is_file():
        raise ValueError('Experience verification has no matching publication intent')
    intent = read_json(path)
    if (intent.get('experience_policy') != config['fingerprint']
            or intent.get('experience_approval') != current['automation_inputs']
            or any(intent.get(key) != candidate.get(field) for key, field in (
                ('candidate_id', 'id'), ('source_hash', 'source_hash'), ('candidate_hash', 'candidate_hash')))
            or intent.get('passed_ab') is not True or intent.get('trigger_validation') != 'passed'):
        raise ValueError('Experience verification did not authorize this exact publication')
    reports = intent.get('verification_results') or []
    if len(reports) != len(harnesses) or {item['harness'] for item in reports} != set(harnesses):
        raise ValueError('Experience verification is missing a required harness')
    for item in reports:
        report = Path(item['report'])
        if (item.get('trusted_pass') is not True or report.is_symlink()
                or not report.resolve().is_relative_to(attempt.resolve())
                or sha256(report.read_bytes()).hexdigest() != item['report_hash']):
            raise ValueError('Experience verification report changed before publication')
    if not any(item['report'] == proof['report'] and item['report_hash'] == proof['report_hash']
               for item in reports):
        raise ValueError('Experience verification was replaced before publication')


def recover_interrupted(config, *, approved=True):
    """Undo an interrupted tree swap when its original policy no longer permits it."""
    from scripts.learning import config_for, staged_candidates
    from scripts.learning_automation import automation_approval
    from scripts.learning_candidates import load_candidate, rollback_candidate
    from scripts.learning_reflection import _candidate_already_written
    from scripts.utils import read_json

    if approved and pending_recovery(config):
        try:
            current_config = config_for(config['root'], trusted_internal=True)
        except (OSError, ValueError):
            current_config = None
        if current_config and current_config['root'] == config['root']:
            config = current_config
        else:
            approved = False

    recovered = []
    for candidate in staged_candidates(config['state'], limit=None):
        lesson = candidate.get('lesson') or {}
        if candidate['status'] != 'applying' or lesson.get('experience_hypothesis') is not True:
            continue
        record, _ = load_candidate(candidate_id=candidate['id'], state_dir=config['state'])
        workspace = (record.get('verification') or {}).get('workspace')
        if not workspace:
            continue
        attempt = Path(workspace).parent
        path = attempt / 'publication-intent.json'
        if (not attempt.resolve().is_relative_to((config['state'] / 'batches').resolve())
                or path.is_symlink() or not path.is_file()):
            continue
        intent = read_json(path)
        if (not intent.get('experience_policy') or intent.get('candidate_id') != record['id']
                or intent.get('candidate_hash') != record['candidate_hash']
                or Path(record['project_root']) != config['root']):
            continue
        try:
            current = (approved and intent['experience_policy'] == config['fingerprint']
                       and intent.get('experience_approval') == config.get('automation_inputs')
                       and allowed(config, lesson.get('topic'), record['name'], kind=record['kind'])
                       and automation_approval(config) == config.get('automation_inputs'))
        except (OSError, KeyError, TypeError, ValueError):
            current = False
        if not current and _candidate_already_written(config, record):
            rollback_candidate(candidate_id=record['id'], state_dir=config['state'])
            recovered.append(record['id'])
    return recovered


def recovery_scope(project):
    """Find the owning journal without requiring a valid or approved policy."""
    from scripts.learning import has_project_boundary, learning_state, read_learning_config
    from scripts.learning_defaults import RECORD, native_root

    path = Path(project).resolve()
    home = Path.home().resolve()
    native = native_root(path) if path.is_dir() else path
    for root in (path, *path.parents):
        if root == home and (has_project_boundary(path, home)
                             or (native != home and (learning_state(native) / RECORD).is_file())):
            break
        state = learning_state(root)
        try:
            snapshot = read_learning_config(root)
        except (OSError, ValueError):
            return {'root': root, 'state': state}
        # A previous enrollment identifies the authored scope even if its
        # policy was deleted or the invocation is below a native marker.
        if snapshot is not None or (state / 'enabled').is_file():
            return {'root': root, 'state': state}
    return {'root': native, 'state': learning_state(native)}


def pending_recovery(scope):
    from scripts.learning import staged_candidates

    return any(item['status'] == 'applying' and (item.get('lesson') or {}).get('experience_hypothesis') is True
               for item in staged_candidates(scope['state'], limit=None))


def wake_recovery(project):
    """Schedule rollback for an interrupted exact snapshot even after revocation."""
    from scripts.learning import wake

    scope = recovery_scope(project)
    if pending_recovery(scope):
        wake(scope)
