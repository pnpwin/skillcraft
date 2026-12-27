"""An explicit, idempotent second look at one unresolved ordinary task lesson."""
from hashlib import sha256
import json
import re


PREFIX = 'task-retry-'


def identity(original):
    return sha256(('task-review-v1:' + original).encode()).hexdigest()


def _exact_route(config, saved):
    # The journal sanitizes and bounds text. Require the exact single-target
    # proposal in the original worker's receipt, never a clipped reconstruction.
    from scripts.learning import read_regular
    from scripts.utils import parse_json_response

    batch = saved.get('reflection_batch')
    if type(batch) is not int or batch < 1:
        return False
    folder = config['state'] / 'batches' / str(batch) / (PREFIX + saved['retry_of'])
    try:
        # A second optimizer is possible only for a multi-target first answer.
        # Restrict transfer retries to unambiguous single-target responses.
        path = folder / 'reflector' / 'response.txt'
        if path.resolve(strict=True) != path or (folder / 'reflector-target').exists():
            return False
        raw = read_regular(path, max_bytes=64000)
        if not raw:
            return False
        proposal = parse_json_response(raw[0].decode('utf-8'))
        return (isinstance(proposal, dict) and proposal.get('decision') == 'draft'
                and all(proposal.get(key) == saved.get(key) for key in ('rule', 'applies_when', 'source_ids'))
                and proposal.get('matches') == saved['targets'] and proposal.get('examples') == saved['task_evidence']
                and all(proposal.get(key) == '' for key in ('name', 'old_text', 'new_text', 'skill_md'))
                and not any(proposal.get(key) for key in ('script_changes', 'reference_changes', 'script_templates')))
    except (OSError, KeyError, TypeError, ValueError):
        return False


def source(config, db, original, rows, *, initial_only=False):
    """Match the exact original evidence and its approved selection on every attempt."""
    from scripts.learning_reflection import POLICY, _key

    record = db.execute('SELECT * FROM learning_lessons WHERE id=?', (original,)).fetchone()
    if not record or record['policy'] != POLICY or record['candidate_id'] is not None:
        raise ValueError('Expected an unresolved ordinary task lesson without a candidate')
    saved = json.loads(record['lesson'])
    keys = sorted(_key(row) for row in rows)
    canonical = sha256(json.dumps(keys).encode()).hexdigest()
    if not initial_only and saved.get('retry_of') == canonical and original == identity(canonical):
        # A previous retry may have stopped locally on the vocabulary check.
        # Reassess that exact rule once, never a rejection by either reviewer.
        from scripts.learning_home import PORTABILITY_ERROR, VOCABULARY_ERROR

        first = source(config, db, canonical, rows, initial_only=True)
        if (saved.get('reason') not in (PORTABILITY_ERROR, VOCABULARY_ERROR)
                or saved.get('home_witness') or saved.get('transfer_review')
                or saved.get('targets') != [saved.get('name')] or saved.get('name') not in first['targets']
                or config.get('scope') != 'project' or not _exact_route(config, saved)):
            raise ValueError('Only a portable-text validation failure can return to the transfer checks')
    elif canonical != original or 'retry_of' in saved:
        raise ValueError('Expected the original completed task group')
    if (not rows or any(row['kind'] != 'task' for row in rows)
            or saved.get('lesson_id') != original or saved.get('status') != 'needs_review'
            or saved.get('candidate_id') or saved.get('contradiction') or saved.get('draft_only')
            or saved.get('task_policy') != config['fingerprint']
            or (not saved.get('task_evidence') and saved.get('recovery') != 'quote')
            or not (saved.get('targets') or retry_creation(saved))
            or not saved.get('rule') or not saved.get('applies_when')
            or sorted(saved.get('considered_task_ids', ())) != sorted(row['id'] for row in rows)
            or sorted(json.loads(record['source_keys'])) != keys):
        raise ValueError('Only a current, non-conflicting task suggestion with its original evidence can be retried')
    return saved


def rebase_target(config, saved, rows):
    """Recover the original dialogue binding and its exact enrolled local target."""
    from scripts import learning_deliverables as delivered
    from scripts.learning_worker import source_identity

    name, version = rows[0]['skill'], rows[0]['version']
    settings = config.get('skills', {}).get(name)
    policy = config.get('automation') or {}
    if (saved.get('recovery') != 'rebase' or saved.get('retry_of') or saved.get('name') != name
            or saved.get('targets') != [name] or not name or not version
            or any((row['skill'], row['version']) != (name, version) for row in rows)
            or not settings or 'linked_target' in settings or name in config.get('excluded_skills', ())
            or config.get('task_profile') is not None or config.get('automation_needs_approval')
            or not policy.get('reflect') or not policy.get('improve')
            or policy.get('ab_before_apply') is not False):
        raise ValueError('Cannot rebase outside the original enrolled task target')
    path, linked = source_identity(config, settings)
    if not path or linked:
        raise ValueError('Cannot rebase outside the original enrolled task target')
    cited = [row for row in rows if row['id'] in saved['source_ids']]
    if saved['source_ids'] != sorted(row['id'] for row in cited):
        raise ValueError('The original dialogue citations are missing')
    delivered.validate_sources(cited, saved, {'kind': 'revision', 'name': name, 'source_hash': version})
    return path, version


def validate_rebase(config, db, rows, lesson, candidate, *, before_snapshot=None):
    """Rebuild the link between historical dialogue and the reviewed current snapshot."""
    from scripts.learning_tasks import validate
    from scripts.utils import tree_hash

    original = lesson.get('retry_of')
    considered = lesson.get('considered_task_ids')
    if (not isinstance(original, str) or not re.fullmatch('[a-f0-9]{64}', original)
            or lesson['lesson_id'] != identity(original) or candidate['id'] != 'lesson-' + lesson['lesson_id'][:24]
            or candidate['kind'] != 'revision' or not isinstance(considered, list)
            or not {row['id'] for row in rows} <= set(considered)):
        raise ValueError('The rebased draft does not match the original task retry')
    original_rows = db.execute(
        'SELECT * FROM observations WHERE id IN (SELECT value FROM json_each(?))',
        (json.dumps(considered),)).fetchall()
    saved = source(config, db, original, original_rows, initial_only=True)
    path, historical_version = rebase_target(config, saved, original_rows)
    current_version = tree_hash(before_snapshot or path)
    expected = {'path': str(path), 'dialogue_version': historical_version,
                'current_version': current_version, 'original_dialogue': saved['dialogue_digest']}
    if (lesson.get('rebase_source') != expected or current_version == historical_version
            or candidate['name'] != saved['name'] or candidate['source_hash'] != current_version
            or candidate['source_path'] != str(path) or candidate['target_path'] != str(path)):
        raise ValueError('The rebased draft no longer matches the original dialogue and current source')
    validate(db, config, original_rows,
             original=(candidate['name'], current_version) if before_snapshot else None)
    return historical_version


def plan(config, db, original):
    from scripts.learning_batch import _rows_for_item, _scope_hash
    from scripts.learning_tasks import validate

    policy = config.get('automation') or {}
    if (not re.fullmatch('[a-f0-9]{64}', original) or config.get('automation_needs_approval')
            or not policy.get('reflect') or policy.get('ab_before_apply') is not False
            or config.get('task_profile') is not None):
        raise ValueError('Retry requires a full lesson ID and approved ordinary task Reflect')
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_lessons'").fetchone():
        raise ValueError('No saved lessons in this scope')
    if db.execute('SELECT 1 FROM learning_lessons WHERE id=?', (identity(original),)).fetchone():
        return []
    record = db.execute('SELECT lesson,topic FROM learning_lessons WHERE id=?', (original,)).fetchone()
    if not record:
        raise ValueError('Unknown lesson in this scope')
    batch = json.loads(record['lesson']).get('reflection_batch')
    for item in db.execute(
            "SELECT * FROM learning_batch_items WHERE batch_id=? AND topic=? AND scope_hash=? "
            "AND operation='reflect' AND source_table='observations' AND status='done'",
            (batch, record['topic'], _scope_hash(config))):
        result = json.loads(item['result'] or '{}')
        if result.get('status') != 'needs_review' or (result.get('candidate') or {}).get('lesson_id') != original:
            continue
        rows = _rows_for_item(db, item)
        source(config, db, original, rows)
        validate(db, config, rows)
        return [{'operation': 'reflect', 'name': PREFIX + original, 'topic': item['topic'],
                 'source_table': 'observations', 'rows': rows}]
    raise ValueError('Original task review is missing or its approved scope has changed')


def retry_creation(saved):
    # A missing quote can also prevent an otherwise eligible new-skill draft.
    # This never permits redirecting the retry to an existing or different skill.
    return (saved.get('recovery') == 'quote' and saved.get('targets') == []
            and isinstance(saved.get('name'), str) and bool(saved['name']))


def reconsiderable(saved):
    """Allow a new independent observation to support a fresh comparison, never a conflicting draft."""
    return (saved.get('status') == 'needs_review' and not saved.get('candidate_id')
            and not saved.get('contradiction') and not saved.get('draft_only')
            and not saved.get('transfer_review') and saved.get('considered_task_ids')
            and not saved.get('retry_of') and saved.get('recovery') != 'owner')


def automatic_lesson(config, db, *, now=None):
    """Find one recoverable first decision with a still valid, exact source receipt."""
    from scripts.learning_automation import options
    from scripts.learning_after_turn import budget_available

    policy = config.get('automation') or {}
    if (not config.get('continuous_v1') or not config.get('activity_v1') or config.get('task_profile') or not policy.get('reflect')
            or policy.get('ab_before_apply') is not False
            or not options(policy, 'continuous_learning')['reconsider_on_new_evidence']
            or not db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_lessons'").fetchone()
            or not budget_available(db, now=now)):
        return None
    for row in db.execute("SELECT id,lesson FROM learning_lessons WHERE candidate_id IS NULL "
                          "AND json_extract(lesson,'$.status')='needs_review' ORDER BY rowid"):
        data = json.loads(row['lesson'])
        if not reconsiderable(data):
            continue
        targets = data.get('targets') or []
        if ((not targets and not retry_creation(data)) or (len(targets) < 2 and data.get('recovery') not in {'quote', 'context', 'rebase'}
                            and 'unavailable to compare' not in data.get('reason', ''))):
            continue
        if db.execute('SELECT 1 FROM after_turn_attempts WHERE witness=?', (PREFIX + row['id'],)).fetchone():
            continue
        try:
            if plan(config, db, row['id']):
                return row['id']
        except (OSError, KeyError, TypeError, ValueError):
            # A change in eligible evidence or ownership cannot authorize another model attempt.
            continue
    return None
