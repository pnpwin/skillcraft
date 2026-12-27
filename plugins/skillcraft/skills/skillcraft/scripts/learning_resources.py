"""Summarize persisted runner attempts for one automatic Learning window."""
from collections import defaultdict
from datetime import datetime
from html import escape
import json
from pathlib import Path
import sqlite3

METRICS = ('tokens', 'cost', 'cached_tokens', 'wall_time_seconds')
HARNESSES = {'codex', 'opencode', 'hermes'}


def resource_totals(values):
    values = list(values)
    known = [value for value in values if type(value) in {int, float}]
    return {
        'known_sum': sum(known) if known else None,
        'known_count': len(known),
        'unknown_count': len(values) - len(known),
        'total': sum(known) if values and len(known) == len(values) else None,
    }


def _inside_state(path, state):
    try:
        path = Path(path).resolve(strict=True)
        path.relative_to(state)
        return path
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def _read(path, state):
    path = _inside_state(path, state)
    if path is None or not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _usage(values):
    token_parts = values.get('tokens')
    token_parts = token_parts if isinstance(token_parts, dict) else {}
    cache = token_parts.get('cache')
    cache = cache if isinstance(cache, dict) else {}
    return {'tokens': values.get('total_tokens'),
            'cost': values.get('cost'),
            'cached_tokens': values.get('cached_tokens', values.get('cache_read_tokens', cache.get('read')))}


def _attempts(folder, state, phase, harness):
    if '.retry-' not in folder.name:
        for index in (1, 2):
            prior = folder.with_name(f'{folder.name}.retry-{index}')
            if _inside_state(prior, state) == prior:
                yield from _attempts(prior, state, phase + '.retry', harness)
    run = _read(folder / 'run.json', state)
    request = _read(folder / 'request.json', state)
    usage = _read(folder / 'usage.json', state)
    if not (run or usage or request) or run.get('status') in {'not_started', 'skipped'}:
        return
    timing = _read(folder / 'timing.json', state)
    harness = run.get('harness') or request.get('harness') or harness
    harness = harness if isinstance(harness, str) and harness in HARNESSES else 'unknown'
    executor = usage.get('executor') or {}
    status = run.get('status', 'unknown')
    if status == 'preflight_error' and request.get('admission_required') is True:
        # A stable automatic request may already have reached the provider.
        status = 'unknown'
    yield {'path': str(folder), 'stage': phase, 'harness': harness,
           'status': status, 'model_run': status != 'preflight_error',
           **_usage(executor), 'wall_time_seconds': timing.get('total_duration_seconds')}
    maintenance = usage.get('maintenance')
    if isinstance(maintenance, dict) and maintenance:
        yield {'path': str(folder), 'stage': f'{phase}.maintenance', 'harness': harness,
               'status': 'unknown', **_usage(maintenance), 'wall_time_seconds': None}


def _eval_attempts(workspace, state, harness, *, trigger=False):
    for case in sorted(workspace.glob('eval-*')):
        for folder in sorted(case.glob('*/run-*')):
            if not folder.is_dir():
                continue
            phase = 'trigger' if trigger else 'main_ab'
            yield from _attempts(folder, state, phase, harness)
            yield from _attempts(folder / 'judge', state, f'{phase}.judge', harness)
    if not trigger and (workspace / 'pilot').is_dir():
        for sample in _eval_attempts(workspace / 'pilot', state, harness):
            yield {**sample, 'stage': sample['stage'].replace('main_ab', 'pilot', 1)}


def _revision_attempt(item, state, batch_id, db):
    if db is None:
        return None
    try:
        row = db.execute(
            'SELECT r.checkpoint, r.path FROM revisions r '
            'JOIN checkpoints c ON c.id=r.checkpoint '
            'WHERE c.witness=? AND r.skill=?',
            (f'automation:{batch_id}:{item["name"]}', item['name']),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    attempt = state / 'revisions' / str(row[0]) / item['name']
    persisted = _inside_state(row[1], state)
    if persisted is None or persisted != attempt or not persisted.is_dir():
        return None
    return attempt


def _revision_review_attempts(candidate_id, state):
    """Yield independent preservation reviews for one staged candidate."""
    if (not isinstance(candidate_id, str) or not candidate_id or candidate_id in {'.', '..'}
            or Path(candidate_id).name != candidate_id):
        return
    state = Path(state).resolve()
    reviews = state / 'candidates' / candidate_id / 'revision-reviews'
    for folder in sorted(reviews.glob('attempt-*/review')):
        review = _inside_state(folder, state)
        if review is not None and review.is_dir():
            yield from _attempts(review, state, 'revision-review', None)


def _task_review_attempts(candidate_id, state, batch_id):
    if (not isinstance(candidate_id, str) or not candidate_id or candidate_id in {'.', '..'}
            or Path(candidate_id).name != candidate_id):
        return
    root = state / 'candidates' / candidate_id
    if _inside_state(root, state) != root:
        return
    for folder in sorted(root.glob('task-review-*')):
        if _inside_state(folder, state) != folder:
            continue
        owner = _read(folder / 'batch.json', state).get('batch_id')
        if owner is not None and owner != batch_id:
            continue
        for phase in ('outcome', 'outcome-recheck', 'review'):
            yield from _attempts(folder / phase, state, 'task-' + phase, None)


def _script_ab_attempts(candidate_id, state):
    if (not isinstance(candidate_id, str) or not candidate_id or candidate_id in {'.', '..'}
            or Path(candidate_id).name != candidate_id):
        return
    workspace = _inside_state(Path(state) / 'candidates' / candidate_id / 'script-ab', state)
    if workspace is None or not workspace.is_dir():
        return
    for run in sorted(workspace.glob('attempt-*/*/runs/*/*/*/run.json')):
        folder = _inside_state(run.parent, state)
        if folder is not None:
            yield from _attempts(folder, state, 'script-ab', None)


def _item_attempts(item, state, batch_id, db=None):
    result = item.get('result') or {}
    result = result.get('candidate', result) if 'candidate' in result and 'status' in result else result
    candidate_id = result.get('candidate_id') or result.get('id')
    candidate = result.get('candidate')
    while not isinstance(candidate_id, str) and isinstance(candidate, dict):
        candidate_id = candidate.get('candidate_id') or candidate.get('id')
        candidate = candidate.get('candidate')
    yield from _task_review_attempts(candidate_id, state, batch_id)
    yield from _revision_review_attempts(candidate_id, state)
    yield from _script_ab_attempts(candidate_id, state)
    operation, name = item['operation'], item['name']
    batch = state / 'batches' / str(batch_id)
    if operation == 'reflect':
        yield from _attempts(batch / name / 'experience', state, 'experience-discovery', None)
        yield from _attempts(batch / name / 'reflector', state, 'reflection', None)
        yield from _attempts(batch / name / 'reflector-target', state, 'target-selection', None)
        if _inside_state(batch / name, state) == batch / name:
            for folder in sorted((batch / name).glob('reflector-page-*')):
                yield from _attempts(folder, state, 'catalog-coverage', None)
        reviews = batch / name / 'linked-reviews'
        if _inside_state(reviews, state) == reviews:
            for folder in sorted(reviews.glob('reflect-*/review')):
                yield from _attempts(folder, state, 'linked-review', None)
        # Journals from before batch-owned linked reviews stored the runner
        # next to the patch. Never borrow those runs for a newer attempt.
        linked_id = result.get('linked_id')
        if (not reviews.exists() and isinstance(linked_id, str) and len(linked_id) == 64
                and all(c in '0123456789abcdef' for c in linked_id)):
            root = state / 'linked-patches' / linked_id
            if _inside_state(root, state) == root:
                for folder in sorted(root.glob('reflect-*/review')):
                    yield from _attempts(folder, state, 'linked-review', None)
        # Reflection is stored under the topic slot. Evaluation of a draft
        # staged in this batch is stored under the resulting skill name.
        candidate = result.get('candidate')
        name = candidate.get('name') if isinstance(candidate, dict) else None
        if not isinstance(name, str) or not name or name == '..' or Path(name).name != name:
            return
    if operation in {'create', 'reflect', 'reflect-verify'}:
        attempt = batch / name
        yield from _attempts(attempt / 'optimizer', state, 'optimizer', None)
        for workspace in sorted(attempt.glob('trigger-*')):
            harness = workspace.name.removeprefix('trigger-').split('-')[0]
            yield from _eval_attempts(workspace, state, harness, trigger=True)
        for workspace in sorted(attempt.glob('verification-*')):
            yield from _eval_attempts(workspace, state, workspace.name.removeprefix('verification-').split('-')[0])
        return
    if result.get('report') is not None:
        report_path = _inside_state(result.get('report'), state)
        if report_path is None:
            return
        attempt = report_path.parent
    else:
        attempt = _revision_attempt(item, state, batch_id, db)
    if attempt is None:
        return
    yield from _attempts(attempt / 'optimizer', state, 'optimizer', None)
    yield from _attempts(attempt / 'revision-review', state, 'revision-review', None)
    for workspace in sorted(attempt.glob('ab-*')):
        yield from _eval_attempts(workspace, state, workspace.name.removeprefix('ab-'))
    for workspace in sorted(attempt.glob('trigger-*')):
        harness = workspace.name.removeprefix('trigger-').split('-')[0]
        yield from _eval_attempts(workspace, state, harness, trigger=True)


def _summary(samples):
    model = [row for row in samples if row.get('model_run') is not False]
    result = {metric: resource_totals(row.get(metric) for row in model) for metric in METRICS}
    result.update(model_runs=sum(row.get('model_run') is True for row in samples),
                  runner_attempts=sum('model_run' in row for row in samples),
                  failed_runs=sum(row['status'] not in {'completed', 'unknown'} for row in samples),
                  unknown_outcomes=sum(row['status'] == 'unknown' for row in samples))
    if not model:
        for metric in METRICS:
            result[metric].update(known_sum=0, total=0)
    return result


def _groups(samples, key):
    groups = defaultdict(list)
    for row in samples:
        groups[row[key]].append(row)
    return {name: _summary(rows) for name, rows in sorted(groups.items())}


def _elapsed(start, end):
    try:
        return max(0.0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
    except (TypeError, ValueError):
        return None


def _format_metric(value):
    total = value['total']
    if total is not None:
        return str(round(total, 6))
    if value['known_count']:
        return f"{round(value['known_sum'], 6)} + unknown ({value['unknown_count']})"
    return f"unknown ({value['unknown_count']})"


def render_html(report):
    sections = []
    summary = report['summary']
    sections_by_title = [('Batch', {'Total': summary}), ('Stages', report['phases']),
                         ('Harnesses', report['harnesses'])]
    for item in report['candidates']:
        sections_by_title.append((f"{item['operation']} · {item['name']}",
                                  {'Total': item['summary'], **item['harnesses'], **item['phases']}))
    for title, rows in sections_by_title:
        table = []
        for name, row in rows.items():
            values = [name, row['model_runs'], row['runner_attempts'], row['failed_runs'], row['unknown_outcomes'],
                      *(_format_metric(row[metric]) for metric in METRICS)]
            table.append('<tr>' + ''.join(f'<td>{escape(str(value))}</td>' for value in values) + '</tr>')
        sections.append(f'<h2>{escape(title)}</h2><table>'
                        '<thead><tr><th>Name</th><th>Model runs</th><th>Runner attempts</th><th>Failures</th><th>Unknown outcomes</th>'
                        '<th>Tokens</th><th>Reported cost</th><th>Cached input tokens</th><th>Run seconds</th>'
                        '</tr></thead><tbody>' + ''.join(table) + '</tbody></table>')
    return ('<!doctype html><meta charset="utf-8"><title>Learning resource report</title>'
            '<h1>Automatic Learning resources</h1>'
            f"<p>Batch elapsed seconds: {escape(str(report['elapsed_seconds']))}</p>"
            '<p>Cached tokens are shown separately. Missing provider measurements are unknown.</p>'
            + ''.join(sections))


def aggregate_batch_resources(config, batch_id, items, *, created_at=None, updated_at=None, db=None):
    state = Path(config['state']).resolve()
    all_samples = list(_attempts(state / 'batches' / str(batch_id) / 'procedure-comparison',
                                 state, 'procedure-comparison', None))
    candidates = []
    seen = set()
    for item in items:
        samples = []
        for row in _item_attempts(item, state, batch_id, db):
            identity = (row['path'], row['stage'])
            if identity not in seen:
                seen.add(identity)
                samples.append(row)
        all_samples.extend(samples)
        candidates.append({'name': item['name'], 'operation': item['operation'], 'summary': _summary(samples),
                           'phases': _groups(samples, 'stage'), 'harnesses': _groups(samples, 'harness')})
    report = {'schema_version': 1, 'summary': _summary(all_samples), 'phases': _groups(all_samples, 'stage'),
              'harnesses': _groups(all_samples, 'harness'), 'candidates': candidates,
              'elapsed_seconds': _elapsed(created_at, updated_at)}
    html_path = state / 'batches' / str(batch_id) / 'resource-report.html'
    html_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    html_path.write_text(render_html(report), encoding='utf-8')
    return {**report, 'report_html': str(html_path)}
