"""Training exclusions for prospective comparisons, separate from approved eval cases."""
from collections import defaultdict
import json
import re
from hashlib import sha256

from scripts.learning_journal import _digest, _id


def _request_digest(text):
    from scripts.learning_followup_samples import _request_key

    key = _request_key(text)
    return _digest(key) if key is not None else None


def remember_mirrored_request(db, row):
    """Keep the holdout usable after the original profile is no longer available."""
    digest = _request_digest(row['prompt'])
    if not digest:
        return
    db.execute("""CREATE TABLE IF NOT EXISTS followup_hermes_requests (
        attempt TEXT PRIMARY KEY, digest TEXT NOT NULL)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS followup_request_removed AFTER DELETE ON followup_samples BEGIN
        DELETE FROM followup_hermes_requests WHERE attempt=OLD.attempt; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS followup_request_released AFTER UPDATE OF prompt_key ON followup_samples
        WHEN NEW.prompt_key IS NULL BEGIN
        DELETE FROM followup_hermes_requests WHERE attempt=OLD.attempt; END""")
    # The caller has verified the profile and original dialogue on reimport.
    db.execute("""INSERT INTO followup_hermes_requests VALUES(?,?)
                  ON CONFLICT(attempt) DO UPDATE SET digest=excluded.digest
                  WHERE digest<>excluded.digest""", (row['id'], digest))


def _local_originals(source, rows):
    """Use only the already open profile. A saved digest can predate selector matching."""
    from scripts.learning_journal_hermes import _profile

    local = _profile(source) if source is not None else None
    if not local:
        return {}
    attempts = [attempt for _, _, _, _, _, harness, attempt, profile, *_ in rows
                if harness == 'hermes' and profile == local]
    if not attempts:
        return {}
    return {attempt: (prompt, answer) for attempt, prompt, answer in source.execute("""
        SELECT a.id,u.excerpt,v.excerpt FROM outcome_attempts a
        JOIN messages u ON u.seq=a.user_seq JOIN messages v ON v.seq=a.answer_seq
        WHERE a.origin='live' AND a.id IN (SELECT value FROM json_each(?))""", (json.dumps(attempts),))}


def _fingerprints(db, source=None):
    if db is None or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='followup_samples'").fetchone():
        return []
    rows = db.execute("""
        SELECT s.session_id,s.prompt_key,s.answer_key,s.prompt_words,s.answer_words,t.harness,s.attempt,t.profile_id,
               s.dialogue_hash,u.excerpt,v.excerpt
        FROM followup_samples s JOIN outcome_attempts a ON a.id=s.attempt
        JOIN outcome_tasks t ON t.id=a.task
        LEFT JOIN messages u ON u.seq=a.user_seq LEFT JOIN messages v ON v.seq=a.answer_seq
        WHERE s.prompt_key IS NOT NULL""").fetchall()
    if not rows:
        return []
    mirrored = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='followup_hermes_requests'").fetchone():
        mirrored = dict(db.execute("SELECT attempt,digest FROM followup_hermes_requests"))
    originals = _local_originals(source, rows)
    result = []
    for session, key, reply, n, m, harness, attempt, profile, dialogue, prompt, answer in rows:
        digest = mirrored.get(attempt)
        if attempt in originals:
            prompt, answer = originals[attempt]
        if prompt and answer and _digest(prompt, answer) == dialogue:
            digest = _request_digest(prompt)
        result.append((session, key, reply, n, m, harness, attempt, profile, digest))
    return result


def _requests(text):
    """Match complete requests, quoted material and explicitly framed turns."""
    from scripts.learning_followup_samples import _INTRO, _QUOTES, _TRANSFORM

    def instruction(value):
        task = _INTRO.sub('', value.lstrip())
        return _TRANSFORM.search(re.split(r'[:\n]', task, maxsplit=1)[0])

    yield text
    if text.lstrip().startswith('>'):
        text = re.sub(r'(?m)^[ \t]*> ?', '', text)
        yield text

    # Compare explicitly quoted material even inside another instruction.
    # An apostrophe within a word is not a closing quote.
    boundaries = re.sub(r"(?<=\w)['’](?=\w)", '_', text)
    for left, right in _QUOTES.items():
        if left in boundaries:
            for match in re.finditer(rf'{left}([^{left}{right}]+){right}', boundaries):
                yield text[match.start(1):match.end(1)]

    # A complete request owns its entire payload, including any role
    # labels in the data. A transcript can contain several such requests.
    if instruction(text):
        return
    for turn in re.split(r'(?im)^[ \t]*(?:user|assistant|пользователь|ассистент):[ \t]*', text):
        if not turn:
            continue
        if turn != text:
            yield turn
        if instruction(turn):
            continue
        for line in turn.splitlines():
            body = line.lstrip('> \t')
            if body != turn:
                yield body
            if ':' in body and not instruction(body):
                yield body.partition(':')[2]


def _encoded_messages(text):
    """Unwrap complete JSON strings, leaving escapes inside their payload intact."""
    from scripts.learning_history_patterns import JSON_STRING

    for token in JSON_STRING.finditer(text):
        if '\\' not in token[1]:
            continue
        try:
            message = json.loads(token[0])
        except ValueError:
            continue
        if ':' in message or '\n' in message:
            yield message


def _matcher(retained):
    from scripts.learning import sanitize
    from scripts.learning_followup_samples import _INTRO, _INTRODUCTIONS, _request_keys
    from scripts.learning_history import _spellings

    prompts, lengths = defaultdict(set), defaultdict(lambda: defaultdict(set))
    requests, legacy = defaultdict(set), defaultdict(set)
    for _, prompt, answer, n, m, harness, attempt, _, request in retained:
        if request:
            requests[request].add(attempt)
        elif harness == 'hermes':
            legacy[prompt].add(attempt)
        prompts[prompt].add(attempt)
        lengths[n][prompt].add(attempt)
        # Common one-word replies such as "OK" cannot identify a copied task.
        if answer and m > 1:
            lengths[m][answer].add(attempt)

    def copies(text, *, original):
        for task in _requests(text):
            if ':' not in task and '\n' not in task:
                continue
            if requests:
                # A profile can be offline, leaving only a pre-upgrade digest.
                # Secondary history spellings have already decoded string escapes.
                for key in _request_keys(task, original=original):
                    yield from requests.get(_digest(key), ())
            if legacy:
                # Old mirrors can only recognize a normalized prompt. Compare
                # the incoming task with each supported single introduction.
                body = _INTRO.sub('', task.strip())
                words = ' '.join(re.findall(r'\w+', sanitize(body, limit=None).casefold()))
                for intro in _INTRODUCTIONS:
                    digest = sha256(f'{intro} {words}'.encode()).hexdigest()
                    yield from legacy.get(digest, ())

    def matches(fields, keys=()):
        for key in keys:
            yield from prompts.get(key, ())
        for field in fields:
            if not isinstance(field, str) or not field:
                continue
            for spelling in _spellings(field):
                if requests and spelling != field:
                    for message in _encoded_messages(field):
                        yield from copies(message, original=True)
                if ':' in spelling or '\n' in spelling:
                    yield from copies(spelling, original=spelling == field)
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
    from scripts.learning_journal_hermes import _profile

    retained = _fingerprints(db, source)
    if not retained:
        return
    matches = _matcher(retained)
    query = _session_query(source)
    profile = _profile(source) or ''
    links = {(_id(session), profile, attempt) for session in sessions if session
             for key, *texts in source.execute(query, ('hermes', session))
             for attempt in matches(texts, (key,))}
    if links:
        db.execute("""CREATE TABLE IF NOT EXISTS followup_hermes_links (
            session_id TEXT, profile_id TEXT, attempt TEXT, PRIMARY KEY(session_id,profile_id,attempt))""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS followup_link_removed AFTER DELETE ON followup_samples BEGIN
            DELETE FROM followup_hermes_links WHERE attempt=OLD.attempt; END""")
        db.executemany("INSERT OR IGNORE INTO followup_hermes_links VALUES(?,?,?)", links)


def protected(db, config=None):
    """Match the held session, later copies of its prompt and quoted material."""
    retained = _fingerprints(db)
    if config and config.get('task_profile'):
        from scripts.learning_profile import shared_journal
        with shared_journal(config) as shared:
            retained.extend(_fingerprints(shared, db))
    if not retained:
        return None

    sessions = defaultdict(set)
    for session, _, _, _, _, harness, _, profile, _ in retained:
        sessions[harness, session].add(profile)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'followup_hermes_links' in tables:
        for session, profile in db.execute("""
                SELECT l.session_id,l.profile_id FROM followup_hermes_links l JOIN followup_samples s USING(attempt)
                WHERE s.prompt_key IS NOT NULL"""):
            sessions['hermes', session].add(profile)
    matches = _matcher(retained)
    query = _session_query(db)
    checked = set()

    profiles = {}

    def owner(session_id, turn):
        # Feedback keeps native session IDs. Only distinguish owners
        # when the existing turn receipt identifies exactly one profile.
        if not turn or not {'outcome_tasks', 'outcome_attempts'} <= tables:
            return ''
        key = session_id, _id(turn)
        if key not in profiles:
            owners = db.execute("""
                SELECT DISTINCT t.profile_id FROM outcome_tasks t JOIN outcome_attempts a ON a.task=t.id
                WHERE t.harness='hermes' AND t.session_id=? AND a.turn_id=?""", key).fetchall()
            profiles[key] = owners[0][0] if len(owners) == 1 else ''
        return profiles[key]

    def blocked(harness, session, fields, keys=(), *, turn=None):
        # A later turn can depend on an earlier quote without repeating it.
        # Only inspect sessions present in this training or import request.
        identity = harness, _id(session)
        profile = owner(identity[1], turn) if harness == 'hermes' and session else ''
        if session and identity not in checked:
            checked.add(identity)
            for key, *texts in db.execute(query, (harness, session)):
                if any(matches(texts, (key,))):
                    sessions[identity].add(profile)
                    break
        held = sessions.get(identity)
        if held and (not profile or '' in held or profile in held):
            return True
        if any(matches(fields, keys)):
            if session:
                sessions[identity].add(profile)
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
        if not withheld(row['harness'], row['session'], fields, details.get('history_prompt_keys') or (),
                        turn=row['turn']):
            result.append(row)
    # A full observation can reveal a copy after a later note was visited.
    return [row for row in result if not withheld(row['harness'], row['session'], (), turn=row['turn'])]
