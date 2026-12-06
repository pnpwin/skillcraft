"""Import selected native dialogues into the normal Learning reflection queue."""
import json
import os
from pathlib import Path
import re

from scripts.learning import config_for, connection, prompt_key, sanitize
from scripts.learning_after_turn import enqueue_observations
from scripts.learning_automation import automation_approval
from scripts.learning_observations import topic_for, write_observation
from scripts.learning_reflection import historical_rule


_PRIVATE_VALUE = re.compile(
    r'https?://[^\s<>"`]+|(?<![\w/])(?:~|/Users|/home|/private|/tmp|/var|/Volumes)/[^\s<>"`]+'
    r'|\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|\b(?:\d{1,3}\.){3}\d{1,3}\b'
    r'|\b[A-Z][A-Z0-9]{1,15}-\d{2,}\b',
    re.I,
)
_EXCERPT_LIMIT = 700


def _excerpt(raw):
    return sanitize(_PRIVATE_VALUE.sub('[redacted]', raw))[:_EXCERPT_LIMIT]


def history_observations(sessions, turn_ids=()):
    """Keep exact durable owner rules and selected context with native provenance."""
    selected = set(turn_ids)
    found = set()
    observations = []
    inspected = 0
    for session in sessions:
        previous = None
        for turn in session['turns']:
            turn_id = turn['id']
            raw = turn['user'].strip()
            excerpt = _excerpt(raw)
            if not selected or turn_id in selected:
                found.add(turn_id)
                inspected += 1
                rule = bool(excerpt and excerpt == raw and historical_rule(excerpt))
                if excerpt and (rule or selected):
                    # The prior request gives a correction its context. Retain the
                    # final reply only as dialogue, never as proof of execution.
                    prior = previous or turn
                    prompt = _excerpt(prior['user']) or excerpt
                    key = prompt_key(prompt)
                    # Preserve the existing holdout identities before the history
                    # redactor and excerpt limit change the journal text.
                    source_keys = [prompt_key(value) for value in (prior['user'], raw, prior['assistant'])]
                    topic = topic_for(prompt, excerpt) or f'conversation-{key[:16]}'
                    observations.append({
                        'session': session['session'], 'turn': prior['id'], 'feedback_turn': turn_id,
                        'topic': topic, 'excerpt': excerpt,
                        'details': {'prompt': prompt, 'answer': _excerpt(prior['assistant']),
                                    'review_turn': turn_id, 'history_import': True,
                                    'history_prompt_keys': source_keys,
                                    'historical_context': not rule},
                    })
            previous = turn
    if selected - found:
        raise ValueError('A selected turn is missing or incomplete in the selected native sessions')
    return observations, inspected


def _scope(project):
    root = Path(project).resolve(strict=True)
    config = config_for(root, trusted_internal=True)
    if (not config or config['root'] != root or 'sessions' not in config['sources']
            or not (config.get('automation') or {}).get('reflect')
            or config['automation_needs_approval']):
        raise ValueError('History import needs current session and Reflect approval for the exact Learning scope')
    settings = config['automation']['harnesses'].get('codex', {})
    if 'binary' in settings:
        binary = settings['binary']
        if not isinstance(binary, str) or not Path(binary).expanduser().is_absolute():
            raise ValueError('Codex history requires an absolute configured executable path')
    if automation_approval(config) != config.get('automation_inputs'):
        raise ValueError('History import needs current session and Reflect approval for the exact Learning scope')
    return config


def _check_session_scope(config, cwd):
    native = config_for(cwd, trusted_internal=True)
    if not native or any(native[key] != config[key] for key in ('root', 'scope', 'fingerprint')):
        raise ValueError('Codex session belongs to a different or disabled Learning scope')


def _store_observations(db, observations):
    inserted = 0
    queued_ids = set()
    for item in observations:
        session, turn, feedback = item['session'], item['turn'], item['feedback_turn']
        details = dict(item['details'])
        kind = 'historical_context' if details['historical_context'] else 'correction'
        if kind == 'historical_context':
            # Older workers must not mistake archived context for live owner feedback.
            details['history_feedback_turn'] = details.pop('review_turn')
        witness = json.dumps(['codex', session, turn, feedback, kind])
        # Live capture may have filed this feedback against another preceding turn.
        existing = db.execute(
            "SELECT id, witness, details FROM observations WHERE harness='codex' AND session=? "
            "AND kind IN ('correction','historical_context') AND (witness=? "
            "OR json_extract(details,'$.review_turn')=? OR json_extract(details,'$.history_feedback_turn')=?) "
            "ORDER BY id LIMIT 1", (session, witness, feedback, feedback),
        ).fetchone()
        if existing and (existing['witness'] != witness
                         or json.loads(existing['details']).get('history_import') is not True):
            continue
        if not existing:
            inserted += write_observation(
                db, 'codex', session, turn, feedback, kind, item['topic'],
                f'prompt:{details["history_prompt_keys"][0]}', excerpt=item['excerpt'], details=details,
            )
        row = db.execute('SELECT * FROM observations WHERE witness=?', (witness,)).fetchone()
        for queued in enqueue_observations(db, [row]):
            queued_ids.add(queued['id'])
        if existing:
            # Resume the same queued work after a previous import or interruption.
            queued = db.execute(
                "SELECT id FROM after_turn_queue WHERE row_ids=? AND status IN ('pending','running')",
                (json.dumps([existing['id']]),),
            ).fetchone()
            if queued:
                queued_ids.add(queued['id'])
    return inserted, sorted(queued_ids)


def import_history(project, session_ids, *, turn_ids=(), preview=False, run=False):
    from scripts.codex_history import read_codex_history
    from scripts.learning_worker import approved_runner, project_lock, work_imported_history

    config = _scope(project)
    settings = config['automation']['harnesses'].get('codex', {})
    with approved_runner(config, 'codex', settings):
        history_settings = {**settings, 'binary': os.environ['SKILLCRAFT_CODEX']} if 'binary' in settings else settings
        sessions = read_codex_history(config['root'], list(dict.fromkeys(session_ids)),
                                     history_settings, turn_ids=turn_ids,
                                     scope_check=lambda cwd: _check_session_scope(config, cwd))
    observations, inspected = history_observations(sessions, turn_ids)
    report = {'sessions': len(sessions), 'completed_turns_considered': inspected,
              'explicit_rules': sum(not item['details']['historical_context'] for item in observations),
              'contextual_turns': sum(item['details']['historical_context'] for item in observations),
              'preview': preview}
    if preview or not observations:
        return report
    with project_lock(config), connection(config) as db:
        current = _scope(project)
        if current['fingerprint'] != config['fingerprint'] or current['automation_inputs'] != config['automation_inputs']:
            raise ValueError('Learning approval changed while reading historical sessions')
        inserted, queue_ids = _store_observations(db, observations)
        db.commit()
        report.update(imported=inserted, queued=queue_ids)
        if run:
            report['results'] = work_imported_history(config, db, queue_ids)
    return report
