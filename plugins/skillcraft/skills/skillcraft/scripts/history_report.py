"""Stable, excerpt-free CLI projection for unattended history intake."""
import json
import re

from scripts.history_sources import SOURCES, native_id


CONTRACT = 'skillcraft.import-history.v1'


def _status(value):
    return value if isinstance(value, str) and re.fullmatch('[a-z][a-z_]{0,63}', value) else 'unknown'


def queue_receipts(db, ids):
    """Distinguish consumption of a queue entry from a verified Reflect result."""
    receipts = []
    for key in sorted(set(ids)):
        queue = db.execute('SELECT status, batch_id, row_ids FROM after_turn_queue WHERE id=?', (key,)).fetchone()
        if not queue:
            continue
        receipt = {'queue_id': key, 'queue_status': queue['status'], 'batch_id': queue['batch_id'],
                   'outcome': 'unknown', 'candidate_id': None}
        receipts.append(receipt)
        if queue['batch_id'] is None:
            continue
        row = db.execute("""
            SELECT i.status,i.result,i.row_ids FROM learning_batches b JOIN learning_batch_items i ON i.batch_id=b.id
            WHERE b.id=? AND b.after_turn_id=? AND i.operation='reflect' AND i.source_table='observations'
        """, (queue['batch_id'], key)).fetchone()
        if row is None or json.loads(row['row_ids']) != json.loads(queue['row_ids']):
            continue
        result = json.loads(row['result'] or '{}')
        candidate = result.get('candidate') or {}
        receipt['outcome'] = _status(result.get('status') or row['status'])
        if isinstance(candidate, dict) and native_id(candidate.get('candidate_id')):
            receipt['candidate_id'] = candidate['candidate_id']
    return receipts


def error_report(source, reason):
    return {'contract': CONTRACT, 'source': source if source in SOURCES else None,
            'status': 'error', 'reason': reason}


def machine_report(args, report):
    """Never include free-form diagnostics, lessons, profile paths or dialogue."""
    mode = ('preview' if args.preview else 'run' if args.run else
            'reflect_repeated' if args.reflect_repeated else 'save')
    deliveries = report.get('deliveries', [])
    receipts = report.get('receipts', [])
    results = report.get('results', [])
    statuses = {_status(item.get('status')) for item in results}
    statuses.update(_status(link['outcome'].get('status')) for link in report.get('lesson_links', [])
                    if link.get('outcome'))
    statuses.update(item['outcome'] for item in receipts)
    statuses.update(_status(item['status']) for result in results for item in result.get('items', []))
    eligible = report.get('eligible_turns', report.get('contextual_turns', 0) + report.get('explicit_rules', 0))
    reason, code = None, 0
    if args.preview:
        status = 'preview'
    elif any(item['status'] == 'source_changed' for item in deliveries):
        status, reason, code = 'blocked', 'source_changed', 3
    elif statuses & {'blocked', 'interrupted', 'reflection_preflight_error', 'failed', 'error', 'approval_changed'}:
        status, reason, code = 'blocked', 'reflect_failed', 3
    elif mode in ('run', 'reflect_repeated') and (
            any(row['queue_status'] != 'done' for row in receipts)
            or statuses & {'deferred_budget', 'scheduled_due', 'authorization_required', 'service_unavailable'}):
        status, reason, code = 'deferred', 'reflect_pending', 4
    elif args.reflect_repeated:
        status = report['status']
    elif not eligible:
        status = 'ineligible'
        reason = 'no_eligible_turns' if report['completed_turns_considered'] else 'no_completed_turns'
    elif not report.get('imported') and not results:
        status = 'unchanged'
    else:
        status = 'accepted'
    return {
        'contract': CONTRACT, 'source': args.source or 'codex', 'mode': mode, 'status': status, 'reason': reason,
        'sessions': report['sessions'], 'completed_turns_considered': report['completed_turns_considered'],
        'eligible_turns': eligible, 'explicit_rules': report.get('explicit_rules'),
        'contextual_turns': report.get('contextual_turns'), 'imported': report.get('imported', 0),
        'skipped': report.get('skipped', {}), 'deliveries': deliveries, 'queue': receipts,
        'lessons': len(report.get('lessons', [])),
        'results': [{'queue_id': result['queue_id'], 'status': _status(result['status'])} for result in results],
    }, code
