"""Bind independent checks to a retained delivery, never to the proposed patch."""
import json
import re

from scripts import learning_deliverables as delivered
from scripts.learning_history import _excerpt
from scripts.learning_journal import DIGEST, _digest
from scripts.learning_observations import LEGACY_EXCERPT_LIMIT


def measurement_in_answer(db, key, answer):
    """Only a single reported measurement can supply this literal-presence hint."""
    from scripts.learning_turn_facts import turn_facts

    actions = turn_facts(db, *key)['actions']
    reads = [a for a in actions if isinstance(a, dict) and a.get('area') == 'data' and a.get('status') == 'ok']
    if len(reads) != 1 or not isinstance(report := reads[0].get('reported'), dict):
        return None
    measurement = report.get('measurement')
    if not isinstance(measurement, dict):
        return None
    value = measurement.get('value')
    if type(value) not in (int, float) or not -1e15 <= value <= 1e15:
        return None
    # Keep terminal punctuation, but reject parts of numbers (8.5ms, −1,8, 8.e3).
    literal = re.escape(str(value))
    return bool(re.search(rf'(?<![\w.+−-])(?<!\d,){literal}(?!\w|[.,]\w)', answer))


def _retained(db, config, *, only=None):
    """Match the actual delivered text, including a verified resumed Goal."""
    from scripts.learning_codex_continuity import sources

    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'observed_turns', 'task_prompts', 'task_answers'} <= tables:
        return
    continuations, unread = sources(db, config, tables)
    for row in db.execute("""
        SELECT a.id,u.harness,u.session,u.turn,u.excerpt AS prompt,v.excerpt AS answer,
               p.excerpt AS request,r.excerpt AS result
        FROM outcome_attempts a JOIN messages u ON u.seq=a.user_seq
        JOIN messages v ON v.seq=a.answer_seq AND v.harness=u.harness AND v.session=u.session AND v.turn=u.turn
        JOIN observed_turns t ON t.harness=u.harness AND t.session=u.session AND t.turn=u.turn
        LEFT JOIN task_prompts p ON p.seq=u.seq LEFT JOIN task_answers r ON r.seq=v.seq AND r.complete=1
        WHERE a.origin='live' AND a.state='completed' AND u.role='user' AND v.role='assistant' AND u.seq<v.seq
          AND t.prompt=u.excerpt AND t.answer=v.excerpt
          AND (? IS NULL OR a.id IN (SELECT value FROM json_each(?)))""",
                          (None, None) if only is None else (1, json.dumps(sorted(only)))):
        if (len(row['prompt']) >= LEGACY_EXCERPT_LIMIT and not row['request']
                or len(row['answer']) >= LEGACY_EXCERPT_LIMIT and not row['result']):
            continue
        prompt, answer = row['request'] or row['prompt'], row['result'] or row['answer']
        if row['harness'] == 'codex':
            link = row['session'], row['turn']
            if link in unread:
                continue
            answer = continuations.get(link, answer)
        if prompt and answer:
            yield row['id'], (_excerpt(prompt, limit=None), _excerpt(answer, limit=None))


def _verified(db, config, candidate):
    proof = candidate['basic_checks']
    row = db.execute('SELECT * FROM learning_lessons WHERE id=? AND candidate_id=?',
                     (proof['lesson_id'], candidate['id'])).fetchone()
    if not row:
        return
    lesson = json.loads(row['lesson'])
    expected = {'policy_hash': config['fingerprint'], 'candidate_hash': candidate['candidate_hash'],
                'source_hash': candidate['source_hash'], 'lesson_id': lesson['lesson_id'],
                'dialogue_digest': lesson['dialogue_digest'], 'status': 'passed'}
    ids = lesson['source_ids']
    if (any(proof.get(k) != v for k, v in expected.items()) or not proof.get('review')
            or not set(ids) <= set(json.loads(row['source_rows'])) or len(set(ids)) != len(ids)):
        return
    rows = db.execute("""SELECT * FROM observations WHERE kind='task'
                         AND id IN (SELECT value FROM json_each(?))""", (json.dumps(ids),)).fetchall()
    if len(rows) != len(ids):
        return
    material = delivered.validate_sources(rows, lesson, candidate)
    delivered.verify(material, proof['dialogue_review'])
    by_id = {r['id']: r for r in rows}
    for task in material:
        r = by_id[task['id']]
        if not r['skill']:
            continue
        applied = any(step.get('basis') == 'model_inference' and step.get('source_id') == r['id']
                      and (step.get('skill'), step.get('version')) == (r['skill'], r['version'])
                      and all(DIGEST.fullmatch(step[key]) for key in ('instruction_sha256', 'outcome_sha256'))
                      for step in lesson.get('inferred_instruction_use', []))
        yield (r['harness'], r['session'], r['turn']), task, applied


def reflect_reviews(db, config, candidates, groups):
    """Reuse only an independent verdict on this exact source response."""
    records = [c for c in candidates if c.get('kind') == 'revision' and c.get('source_id')
               and isinstance(c.get('basic_checks'), dict) and c['basic_checks'].get('binding') == delivered.BINDING]
    if not records or not db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_lessons'").fetchone():
        return {}
    answers = dict(_retained(db, config))
    attempts = {(a['harness'], a['session'], a['turn']): a for group in groups for a in group
                if a['id'] in answers and not a['missing'] and len(a['reads']) == 1}
    reusable = {}
    for c in records:
        try:
            receipt = c['source_id'], c['name'], c['source_hash']
            checked = list(_verified(db, config, c))
            for turn, task, applied in checked:
                a = attempts.get(turn)
                if (not a or receipt not in a['reads']
                        or (task['request'], task['answer']) != answers[a['id']]):
                    continue
                reusable.setdefault((a['id'], *receipt), []).append({
                    'id': _digest('reflect', c['id'], c['basic_checks']['dialogue_digest'], task['id']),
                    'method': 'reflect_review', 'applied': applied,
                    'task_outcome': 'corrected' if task['basis'] == 'correction' else 'success',
                    'instruction_effect': 'unknown'})
        except (AttributeError, KeyError, TypeError, ValueError):
            continue  # Incomplete legacy checks cannot prove a delivered result.
    return reusable
