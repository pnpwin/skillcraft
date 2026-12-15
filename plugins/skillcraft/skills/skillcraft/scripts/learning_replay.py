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
        from scripts.learning_home import PORTABILITY_ERROR

        first = source(config, db, canonical, rows, initial_only=True)
        if (saved.get('reason') != PORTABILITY_ERROR or saved.get('home_witness') or saved.get('transfer_review')
                or saved.get('targets') != [saved.get('name')] or saved.get('name') not in first['targets']
                or config.get('scope') != 'project' or not _exact_route(config, saved)):
            raise ValueError('Only a portable-text validation failure can return to the transfer checks')
    elif canonical != original or 'retry_of' in saved:
        raise ValueError('Expected the original completed task group')
    if (not rows or any(row['kind'] != 'task' for row in rows)
            or saved.get('lesson_id') != original or saved.get('status') != 'needs_review'
            or saved.get('candidate_id') or saved.get('contradiction') or saved.get('draft_only')
            or saved.get('task_policy') != config['fingerprint'] or not saved.get('task_evidence')
            or not saved.get('targets') or not saved.get('rule') or not saved.get('applies_when')
            or sorted(saved.get('considered_task_ids', ())) != sorted(row['id'] for row in rows)
            or sorted(json.loads(record['source_keys'])) != keys):
        raise ValueError('Only a current, non-conflicting task suggestion with its original evidence can be retried')
    return saved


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
