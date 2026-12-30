"""Training exclusions for prospective comparisons, separate from approved eval cases."""
from collections import defaultdict
import json
import re
from hashlib import sha256

from scripts.learning_journal import _id


def _fingerprints(db):
    if db is None or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='followup_samples'").fetchone():
        return []
    return db.execute("""
        SELECT s.session_id,s.prompt_key,s.answer_key,s.prompt_words,s.answer_words,t.harness,s.attempt
        FROM followup_samples s JOIN outcome_attempts a ON a.id=s.attempt
        JOIN outcome_tasks t ON t.id=a.task WHERE s.prompt_key IS NOT NULL""").fetchall()


def _matcher(retained):
    from scripts.learning import sanitize
    from scripts.learning_history import _spellings

    prompts, lengths = defaultdict(set), defaultdict(lambda: defaultdict(set))
    for _, prompt, answer, n, m, _, attempt in retained:
        prompts[prompt].add(attempt)
        lengths[n][prompt].add(attempt)
        # Common one-word replies such as "OK" cannot identify a copied task.
        if answer and m > 1:
            lengths[m][answer].add(attempt)

    def matches(fields, keys=()):
        for key in keys:
            yield from prompts.get(key, ())
        for field in fields:
            if not isinstance(field, str) or not field:
                continue
            for spelling in _spellings(field):
                words = re.findall(r'\w+', sanitize(spelling, limit=None).casefold())
                for n, ids in lengths.items():
                    for offset in range(len(words) - n + 1):
                        digest = sha256(' '.join(words[offset:offset+n]).encode()).hexdigest()
                        yield from ids.get(digest, ())
    return matches


def _session_query(db):
    # Match the same retained text that task planning can use, even if
    # this call considers only a later note. Old journals have previews.
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    columns, joins = 'm.case_key,m.excerpt', ''
    if 'task_prompts' in tables:
        columns += ',p.excerpt'
        joins += ' LEFT JOIN task_prompts p ON p.seq=m.seq AND p.pending_since IS NULL'
    if 'task_answers' in tables:
        columns += ',a.excerpt'
        joins += ' LEFT JOIN task_answers a ON a.seq=m.seq AND a.complete=1'
    return f'SELECT {columns} FROM messages m{joins} WHERE m.harness=? AND m.session=?'


def link_imported_sessions(db, source, sessions):
    """Keep the holdout link, never a copy of the Hermes dialogue."""
    retained = _fingerprints(db)
    if not retained:
        return
    matches = _matcher(retained)
    query = _session_query(source)
    links = {(_id(session), attempt) for session in sessions if session
             for key, *texts in source.execute(query, ('hermes', session))
             for attempt in matches(texts, (key,))}
    if links:
        db.execute("""CREATE TABLE IF NOT EXISTS followup_hermes_links (
            session_id TEXT, attempt TEXT, PRIMARY KEY(session_id,attempt))""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS followup_link_removed AFTER DELETE ON followup_samples BEGIN
            DELETE FROM followup_hermes_links WHERE attempt=OLD.attempt; END""")
        db.executemany("INSERT OR IGNORE INTO followup_hermes_links VALUES(?,?)", links)


def protected(db, config=None):
    """Match the held session, later copies of its prompt and quoted material."""
    retained = _fingerprints(db)
    if config and config.get('task_profile'):
        from scripts.learning_profile import shared_journal
        with shared_journal(config) as shared:
            retained.extend(_fingerprints(shared))
    if not retained:
        return None

    sessions = {(harness, session) for session, _, _, _, _, harness, _ in retained}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='followup_hermes_links'").fetchone():
        sessions.update(('hermes', row[0]) for row in db.execute("""
            SELECT l.session_id FROM followup_hermes_links l JOIN followup_samples s USING(attempt)
            WHERE s.prompt_key IS NOT NULL"""))
    matches = _matcher(retained)
    query = _session_query(db)
    checked = set()

    def blocked(harness, session, fields, keys=()):
        # A later turn can depend on an earlier quote without repeating it.
        # Only inspect sessions present in this training or import request.
        identity = harness, _id(session)
        if session and identity not in checked and identity not in sessions:
            checked.add(identity)
            for key, *texts in db.execute(query, (harness, session)):
                if any(matches(texts, (key,))):
                    sessions.add(identity)
                    break
        if identity in sessions:
            return True
        if any(matches(fields, keys)):
            if session:
                sessions.add(identity)
            return True
        return False
    return blocked


def training_rows(db, rows, *, config=None):
    withheld = protected(db, config)
    if not withheld:
        return rows
    result = []
    for row in rows:
        details = json.loads(row['details']) if 'details' in row.keys() else {}
        fields = [row['excerpt'] if 'excerpt' in row.keys() else row['note'],
                  details.get('prompt'), details.get('answer')]
        # A periodic or scheduled note can point at the same turn without
        # carrying the prompt that quoted a held answer. Hermes stores the
        # approved excerpt on the observation, not the shared message stub.
        if not details.get('prompt') and row['session'] and row['turn']:
            key = row['harness'], row['session'], row['turn']
            fields.extend(r[0] for r in db.execute("""
                SELECT excerpt FROM messages WHERE harness=? AND session=? AND turn=? AND role='user'
                UNION SELECT json_extract(details,'$.prompt') FROM observations
                WHERE harness=? AND session=? AND turn=? AND json_valid(details)""", (*key, *key)))
        if isinstance(details.get('case'), dict):
            fields.append(details['case'].get('prompt'))
        if not withheld(row['harness'], row['session'], fields, details.get('history_prompt_keys') or ()):
            result.append(row)
    # A full observation can reveal a copy after a later note was visited.
    return [row for row in result if not withheld(row['harness'], row['session'], ())]
