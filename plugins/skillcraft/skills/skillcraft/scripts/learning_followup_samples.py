"""Reserve a later task in the transaction that records its first complete answer."""
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from decimal import Decimal
from hashlib import sha256
from typing import NamedTuple

from scripts import learning
from scripts.learning_followup import grant
from scripts.learning_journal import _digest, _metadata
from scripts.learning_observations import LEGACY_EXCERPT_LIMIT, observation_kind
from scripts.learning_scheduler_registry import EnrollmentUnavailable, InspectionStopped, WorkerInspection

_TRANSFORM = re.compile(
    r'\b(?:sort|format|convert|rewrite|categorize|classify|group|count|list|extract|summarize|translate|'
    r'compute|calculate|total|normalize|reorder|return|render|transform|arrange|'
    r'отсортируй|упорядочь|преобразуй|переведи|сгруппируй|посчитай|подсчитай|'
    r'перепиши|выдели|извлеки|оформи|отформатируй|верни|классифицируй)\b', re.I)


def _exists(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def counts(db, identity):
    result = {'reserved': 0, 'ready': 0, 'exclusions': {}}
    if _exists(db, 'followup_samples'):
        for status, reason, n in db.execute("""
            SELECT s.status,s.reason,count(*) FROM followup_samples s
            JOIN followup_publications p USING(source_id,publication_id,grant_id)
            JOIN outcome_attempts a ON a.id=s.attempt
            WHERE s.grant_id=? AND (s.status='excluded' OR (a.user_seq>p.after_seq AND s.started_ms>p.opened_ms))
            GROUP BY s.status,s.reason""", (identity,)):
            if status in ('reserved', 'ready'):
                result[status] += n
            elif status == 'excluded':
                result['exclusions'][reason] = result['exclusions'].get(reason, 0) + n
    return result


def _turn(db, attempt):
    return db.execute("""
        SELECT a.*,t.harness,t.session_id,t.profile_id,t.scope_id,u.session,u.turn,
               u.case_key,u.excerpt AS prompt,v.excerpt AS answer,v.bindings
        FROM outcome_attempts a JOIN outcome_tasks t ON t.id=a.task
        JOIN messages u ON u.seq=a.user_seq JOIN messages v ON v.seq=a.answer_seq
        WHERE a.id=? AND a.state='completed' AND t.harness=u.harness AND v.harness=u.harness
          AND u.role='user' AND v.role='assistant' AND u.session=v.session AND u.turn=v.turn
          AND u.seq<v.seq""", (attempt,)).fetchone()


def _reads(db, attempt):
    return db.execute("SELECT DISTINCT source_id,skill,version,basis FROM outcome_reads WHERE attempt=?",
                      (attempt,)).fetchall()


def _standalone(prompt):
    # The first supported comparison is a transformation of supplied text.
    # A runner cannot reconstruct an attachment, prior conversation or live state.
    instruction, *data = re.split(r'[:\n]', prompt, maxsplit=1)
    if (not data or not data[0].strip() or re.search(
            r'\b\w+\.[a-z]+\b|\b(?:chat|conversation|discussion|dialogue|message|reply|session|last|'
            r'чат\w*|разговор\w*|бесед\w*|диалог\w*|сообщени\w*|прошл\w*|последн\w*)\b', instruction, re.I)):
        return False
    return (_TRANSFORM.search(instruction)
        and not re.search(
            r'\b(?:send|post|publish|upload|email|call|execute|deploy|run|update|delete|save|open|'
            r'file|attachment|previous|earlier|above|website|database|'
            r'отправ\w*|опублику\w*|удали\w*|обнови\w*|выполни\w*|запусти\w*|'
            r'сохрани\w*|файл\w*|вложени\w*|предыдущ\w*)\b|https?://|[/\\]\S+[/\\]', prompt, re.I))


def _overlap(db, seq, key, prompt):
    # Keep LIMIT 1 so the SQLite cursor cannot scan ahead past a known
    # copy on the hook path. Only different inputs need another lookup.
    after = 0
    while row := db.execute("""
            SELECT m.seq,CASE WHEN m.excerpt=t.prompt THEN m.excerpt END
            FROM messages m LEFT JOIN observed_turns t USING(harness,session,turn)
            WHERE m.seq>? AND m.seq<? AND m.case_key=? ORDER BY m.seq LIMIT 1""",
            (after, seq, key)).fetchone():
        after, earlier = row
        if earlier == prompt or not different_input(prompt, earlier, key):
            return True
    return False


def _reason(db, config, row, window, started):
    if (type(started) is not int or not window['opened_ms'] < started <= time.time_ns() // 1_000_000
            or row['ordinal'] != 1 or row['origin'] != 'live'
            or row['client'] not in ('codex_cli', 'codex_desktop', 'opencode', 'hermes')
            or db.execute("SELECT 1 FROM messages WHERE harness=? AND session=? AND seq<? LIMIT 1",
                          (row['harness'], row['session'], row['user_seq'])).fetchone()):
        return 'not_a_new_session'
    reads = _reads(db, row['id'])
    if (row['reason'] or len(reads) != 1 or reads[0]['basis'] != 'snapshot'
            or reads[0]['source_id'] != window['source_id'] or reads[0]['version'] != window['version']
            or json.loads(row['bindings']) != {reads[0]['skill']: window['version']}):
        return 'unconfirmed_version'
    # An otherwise text-like task can depend on a second lookup or a real action.
    if row['skipped'] or db.execute("""
            SELECT 1 FROM outcome_events e WHERE e.attempt=? AND e.kind='action'
            AND (e.status NOT IN ('ok','unknown') OR NOT EXISTS (
                 SELECT 1 FROM outcome_reads r WHERE r.attempt=e.attempt AND r.read_id=e.event_id))""",
            (row['id'],)).fetchone():
        return 'requires_tools'
    prompt, answer = row['prompt'], row['answer']
    if (not prompt or not answer or max(len(prompt), len(answer)) >= LEGACY_EXCERPT_LIMIT
            or not row['case_key'] or learning.prompt_key(prompt) != row['case_key']
            or '[redacted]' in prompt or learning.CASE_TAG.search(prompt) or observation_kind(prompt, config)
            or not _standalone(prompt)):
        return 'not_self_contained'
    if _overlap(db, row['user_seq'], row['case_key'], prompt):
        return 'overlap'
    return None


def _store(db, row, window, started, reason, *, profile_stamp=None):
    db.execute("""CREATE TABLE IF NOT EXISTS followup_samples (
        attempt TEXT PRIMARY KEY, source_id TEXT NOT NULL, publication_id TEXT NOT NULL, grant_id TEXT NOT NULL,
        started_ms INTEGER, status TEXT NOT NULL, reason TEXT, profile_stamp TEXT,
        session_id TEXT, prompt_key TEXT, answer_key TEXT, prompt_words INTEGER, answer_words INTEGER,
        dialogue_hash TEXT)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS followup_sample_removed AFTER DELETE ON outcome_attempts BEGIN
        DELETE FROM followup_samples WHERE attempt=OLD.id; END""")
    keys = (None,) * 6
    if not reason:
        prompt, answer = row['prompt'], row['answer']
        keys = (row['session_id'], row['case_key'], learning.prompt_key(answer),
                len(re.findall(r'\w+', prompt.casefold())), len(re.findall(r'\w+', answer.casefold())),
                _digest(prompt, answer))
    db.execute("""INSERT OR IGNORE INTO followup_samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (row['id'], window['source_id'], window['publication_id'], window['grant_id'],
                started if type(started) is int and 0 < started < 2**63 else None,
                'excluded' if reason else 'reserved', reason, profile_stamp, *keys))
    # A repeat import can supply a missing fingerprint for an older mirror.
    if profile_stamp and db.execute("""
            SELECT 1 FROM followup_samples WHERE attempt=? AND profile_stamp=? AND prompt_key IS NOT NULL
            AND dialogue_hash=?""", (row['id'], profile_stamp, _digest(row['prompt'], row['answer']))).fetchone():
        from scripts.learning_followup_holdout import remember_mirrored_request
        remember_mirrored_request(db, row)


def reserve(db, config, attempt, started, *, original=None, profile_stamp=None, received_ms=None):
    """Only mark a reference. Dataset and independent-task checks run off the hook path."""
    identity = grant(config)
    if not identity or not _exists(db, 'followup_publications'):
        return
    window = db.execute("""
        SELECT p.* FROM followup_publications p JOIN outcome_reads r USING(source_id)
        WHERE r.attempt=? AND p.grant_id=? ORDER BY p.source_id LIMIT 1""", (attempt, identity)).fetchone()
    if not window:
        return
    source = original if original is not None else db
    row = _turn(source, attempt)
    shared = _turn(db, attempt) if original is not None else row
    if not row or not shared or row['harness'] == 'hermes' and not profile_stamp:
        return
    reason = _reason(source, config, row, window, started)
    if shared['user_seq'] <= window['after_seq'] or (received_ms is not None and received_ms <= window['opened_ms']):
        reason = 'not_a_new_session'
    if not reason and _exists(db, 'followup_last_import') and db.execute(
            "SELECT 1 FROM followup_last_import WHERE through_seq>=? OR imported_ms>=?",
            (shared['user_seq'], received_ms)).fetchone():
        reason = 'overlap'
    if not reason and original is not None and _overlap(
            db, shared['user_seq'], row['case_key'], row['prompt']):
        reason = 'overlap'
    if not reason and _exists(db, 'followup_samples'):
        if db.execute("""
                SELECT 1 FROM followup_samples s JOIN outcome_attempts a ON a.id=s.attempt
                JOIN outcome_tasks t ON t.id=a.task
                WHERE s.grant_id=? AND s.source_id=? AND s.publication_id=? AND s.status='ready'
                  AND a.client=? AND t.profile_id IS ? AND s.started_ms>? AND a.user_seq>? LIMIT 1""",
                (identity, window['source_id'], window['publication_id'], row['client'], row['profile_id'],
                 window['opened_ms'], window['after_seq'])).fetchone():
            reason = 'already_selected'
    if grant(learning.config_for(config['root'], trusted_internal=True, _clock_only=True)) == identity:
        _store(db, row, window, started, reason, profile_stamp=profile_stamp)


def capture(db, config, key, seq, role, facts, profile):
    """A missing approval or incomplete optional receipt must not lose ordinary observations."""
    if (config.get('automation') or {}).get('followup_comparisons') is not True:
        return
    try:
        started = _metadata(facts).get('fresh_session_ms')
        if profile is not None:
            from scripts.learning_followup_hermes import remember
            remember(db, config, profile, key, seq, role, started)
        elif role == 'assistant':
            row = db.execute("SELECT id FROM outcome_attempts WHERE answer_seq=?", (seq,)).fetchone()
            if row:
                reserve(db, config, row[0], started)
    except (InspectionStopped, EnrollmentUnavailable, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return


def _protected_examples(config, db):
    from scripts.learning_benefit_judge import _protected
    from scripts.learning_reflection import _holdout_cases

    examples = _holdout_cases(config, db)
    sources = [v.get('datasets', {}) for v in (config.get('approval') or {}).values()]
    sources.extend((config.get('automation_inputs') or {}).get('cases', {}).values())
    for item in sources:
        if snapshot := item.get('train'):
            raw, cases = learning.dataset_snapshot(learning.local_path(config['root'], snapshot['path']))
            if sha256(raw).hexdigest() != snapshot['sha256']:
                raise InspectionStopped
            examples.extend(cases)
    return _protected(examples)


def _request(db, config, sample, row, held):
    from scripts import learning_tasks
    from scripts.learning_benefit_judge import _judge_text

    if (not row or _digest(row['prompt'], row['answer']) != sample['dialogue_hash']
            or _reason(db, config, row, sample, sample['started_ms'])):
        return None
    key = row['harness'], row['session'], row['turn']
    entries = learning_tasks._entries(db, config, for_dispatch=True, assessment=True, only_turn=key)
    if len(entries) != 1:
        return None
    details = json.loads(entries[0]['details'])
    if (details.get('continuation') or details.get('prompt') != row['prompt']
            or details.get('answer') != row['answer'] or _judge_text(row['prompt'], held) != row['prompt']
            or not _judge_text(row['answer'], held)):
        return None
    if _earlier_request(db, row['answer_seq'], row['prompt']):
        return None
    return row['prompt']


# Strip conversational framing only. An instruction before a verb, a
# closing sentence or punctuation inside the supplied text can be data.
_INTRODUCTIONS = ('hi', 'hello', 'hey', 'please', 'kindly', 'now', 'also', 'just', 'quickly',
                  'can you', 'could you', 'would you', 'привет', 'здравствуйте', 'пожалуйста',
                  'также', 'теперь', 'прошу', 'будь добр')
_INTRO = re.compile(r'^(?:(?:' + '|'.join(_INTRODUCTIONS) + r')[,!\s]+)+', re.I)
_ANSWER_WRAPPER = re.compile(
    r'(?:(?:return|render|format)\s+(?:(?:the|an?|this|following)\s+)*(?:answer|response|result|output)'
    r'(?:\s+(?:to|for|of|the|this|following|request|question|task))*|'
    r'(?:do|perform)\s+the following (?:sort|task)|'
    r'(?:верни|оформи)\s+(?:ответ|результат)(?:\s+(?:на|для|этот|запрос|вопрос|задачу))*)\b', re.I)
_SORT = re.compile(r'(?:sort|reorder|arrange|отсортируй|упорядочь)\b', re.I)
# A comma in a sentence is not evidence that the sentence is a list.
_TEXT_INPUT = re.compile(
    r'\b(?:text|prose|sentences?|paragraphs?|passages?|phrases?|strings?|literal|verbatim|'
    r'(?:words|letters|characters|tokens|lines)\s+(?:in|of|from|within)|'
    r'текст\w*|предложени\w*|абзац\w*|фраз\w*|буквально|дословно|(?:слова|буквы|символы|строки)\s+(?:в|из))\b', re.I)
_QUOTES = dict(zip("«“‘\"'`", "»”’\"'`"))
_CLOSING_TEXT = (
    r'\s+(?:(?:many\s+)?thank(?:s|\s+you)(?:\s+(?:very much|in advance))?|'
    r'(?:much\s+)?appreciated|cheers|please(?: help)?|all good|take care|'
    r'(?:заранее\s+)?спасибо(?: большое)?|благодарю|пожалуйста)[.!\s]*\Z')
_CLOSING = re.compile(r'(?<=[\w.!?"»”’\'`])' + _CLOSING_TEXT, re.I)
_NUMERIC_CLOSING = re.compile(r'(?<=[\d,;.!?])' + _CLOSING_TEXT, re.I)


def _quoted(text):
    """Recognize a closing outside a pair of quotes, preserving everything inside."""
    value = _CLOSING.sub('', text).rstrip(' .!?')
    if len(value) > 1 and _QUOTES.get(value[0]) == value[-1]:
        return value


# Match the entire instruction, including the numeric subject and optional
# qualifier. A mention, prohibition or change of format is not a declaration.
_NUMERIC_SORT = re.compile(
    r'(?:(?:sort|arrange|reorder)(?: (?:these|the(?: following)?))?(?: (?:numbers|values|decimals))?'
    r'(?: in (?:ascending|descending) order| without (?:rounding|units))?|'
    r'(?:отсортируй|упорядочь)(?: (?:эти|следующие))?(?: (?:числа|значения))?'
    r'(?: по (?:возрастанию|убыванию)| без округления)?)')
_DECIMAL_COMMA = re.compile(
    r'\b(?:(?:with|using|use) (?:a |the )?(?:decimal[ -]commas?|'
    r'commas? (?:as (?:the |a )?)?decimal (?:separators?|marks?))|'
    r'decimal[ -]comma (?:numbers|values|notation)|(?:the )?decimal (?:separator|mark) is (?:a |the )?comma|'
    r'(?:с|используй|используя) (?:десятичн\w* запят\w*|запят\w* как десятичн\w* разделител\w*)|'
    r'десятичн\w* разделител\w* ?[—-] ?запят\w*)\b')
_LIST_QUALIFIER = re.compile(
    r'(?:and |и )?(?:(?:semicolons?|spaces?)(?: between (?:the )?(?:numbers|values|items)|'
    r' as (?:separators?|delimiters?))?|'
    r'(?:instead of|not) (?:a )?decimal points?|no (?:thousands|grouping) (?:marks?|separators?)|'
    r'without rounding|do not round|без (?:округления|единиц))')


def _uses_decimal_comma(instruction):
    text = ' '.join(instruction.casefold().split())
    mark = _DECIMAL_COMMA.search(text)
    if not mark or not _NUMERIC_SORT.fullmatch(text[:mark.start()].rstrip(' ,;.')):
        return False
    tail = text[mark.end():].strip(' ,;.')
    return not tail or _LIST_QUALIFIER.fullmatch(tail) is not None


def _sort_data(instruction, data):
    if _uses_decimal_comma(instruction):
        # A comma before a digit belongs to the number. Treat a final
        # separator and a closing as formatting only for a numeric list.
        numbers = _NUMERIC_CLOSING.sub('', data).rstrip('.!?')
        fields = re.split(r'(?:[;\s]|,(?!\d))+', numbers)
        values = tuple(value for value in fields if value)
        if values and all(re.fullmatch(r'[+-]?\d+(?:,\d+)?', value) for value in values):
            return values
    items = _CLOSING.sub('', data)
    numbers = items.rstrip('.!?')
    if re.fullmatch(r'[\d.,;+\s-]+', numbers):
        return tuple(re.split(r'[,;\s]+', numbers))
    if ',' not in items and ';' not in items:
        return data
    # In a last item like "no thanks", the last word is data. Without
    # a sentence boundary, only remove a separate exclamation.
    if items != data and items[-1].isalpha():
        closing = data[len(items):].strip()
        if not (closing[0].isupper() and closing.endswith('!')):
            return data
    return items.removesuffix('.')


# Only the delimiter outside a quoted selector starts the data. A field
# name can include spaces, escaped quotes or a colon (e.g. "urn:key").
_EXTRACT_TOKEN = re.compile(
    r'"(?:[^"\\\n]++|\\.)*+"|'
    + '|'.join(f'{left}[^{right}\\n]*{right}' for left, right in _QUOTES.items() if left != '"')
    + r'|[:\n]|[^\s:]+')


class _FieldSelector(NamedTuple):
    """A verified object member and its exact span in the instruction."""
    name: str
    start: int
    end: int

    def instruction_key(self, instruction):
        return instruction[:self.start], self.name, instruction[self.end:]


def _json_request(task):
    """Recognize only a simple value request or a named top-level field."""
    from scripts.learning_history_patterns import JSON_STRING

    words = []
    for token in _EXTRACT_TOKEN.finditer(task):
        if token[0] in (':', '\n'):
            instruction, data = ' '.join(words), task[token.end():]
            break
        words.append(token[0])
    else:
        return None
    request = re.fullmatch(
        r'(?:extract|извлеки|выдели) (?:the )?(?:json (.+)|(.+) (?:from|as|из) '
        r'(?:(?:the|the following|this|этого|следующего) )?json(?: object| array)?)', instruction, re.I)
    if not request:
        return None
    target = request[request.lastindex]
    field = re.fullmatch(r'(?:keys and values|fields?|keys?|values?|поле|поля|ключи?|значени[ея])'
                         r'(?: (?:of )?(.+))?', target, re.I)
    spelling = field[1] if field else target
    selector = None
    try:
        document = json.loads(data)
        # Match the entire selector against a real key. Names can themselves
        # be words like "literal". Extra requirements keep the input verbatim.
        if spelling is not None:
            name = spelling
            if name.startswith('"'):
                name = json.loads(name)
            elif len(name) > 1 and _QUOTES.get(name[0]) == name[-1]:
                name = name[1:-1]
            elif not re.fullmatch(r'[\w.-]+', name):
                return None
            if not isinstance(document, dict) or name not in document:
                return None
            # The selector ends the matched target. Other occurrences of the
            # same text (including the operation itself) are not field names.
            end = request.end(request.lastindex)
            selector = _FieldSelector(name, end - len(spelling), end)
        # Keep boundaries, repeated keys, ordering and the exact spelling of numbers.
        tokens = tuple(json.loads(f'"{token}"') if i % 2 else ''.join(token.split())
                       for i, token in enumerate(JSON_STRING.split(data)))
        return instruction, tokens, selector
    except (ValueError, RecursionError):
        return None


def _request_parts(text):
    """Compare complete requests. Unwrap only an explicit request for the answer."""
    task = _INTRO.sub('', text.strip())
    while wrapper := _ANSWER_WRAPPER.match(task):
        value = task[wrapper.end():].lstrip(" \t\r\n:")
        inner = _quoted(value)
        nested = _INTRO.sub('', inner[1:-1].strip() if inner else value)
        if not _standalone(nested):
            break
        task = nested
    parts = re.split(r'[:\n]', task, maxsplit=1)
    if len(parts) != 2:
        return None
    # Preserve the payload verbatim by default. Even the space after a
    # colon can be the character the user asked the worker to count.
    instruction, data = parts
    selector = None
    operation = _TRANSFORM.search(instruction)
    if operation and _SORT.fullmatch(operation[0]) and not _TEXT_INPUT.search(instruction):
        data = _sort_data(instruction, data.strip())
    elif operation and operation[0].lower() in ('translate', 'переведи'):
        data = _quoted(data.strip()) or data
    elif operation and operation[0].lower() in ('extract', 'извлеки', 'выдели'):
        instruction, data, selector = _json_request(task) or (instruction, data, None)
    # A courtesy can change the capitalization of an opening verb or
    # preposition. Preserve literal arguments, including those before the verb.
    if operation and not operation.start():
        instruction = operation[0].lower() + instruction[operation.end():]
    else:
        instruction = re.sub(r'^(?:in|by|в|по)\b', lambda m: m[0].lower(), instruction, flags=re.I)
    return instruction, data, selector


def _request_keys(text, *, original=True):
    """Current identity first, then the original spelling for saved holdouts."""
    parts = _request_parts(text)
    if parts:
        instruction, data, selector = parts
        if original and selector is not None:
            yield selector.instruction_key(instruction), data
        yield instruction, data


def _request_key(text):
    return next(_request_keys(text), None)


def prior_turns_sql(db):
    """Keep the original word-key check separate from complete requests seen by Reflect."""
    join = ''
    prompt = f'CASE WHEN length(u.excerpt)<{LEGACY_EXCERPT_LIMIT} THEN u.excerpt END'
    if _exists(db, 'task_prompts'):
        join = 'LEFT JOIN task_prompts p ON p.seq=u.seq AND p.pending_since IS NULL'
        prompt = f'coalesce(p.excerpt,{prompt})'
    return f"""
        SELECT u.seq AS user_seq,v.seq AS answer_seq,u.harness,u.case_key,
               CASE WHEN u.excerpt=t.prompt THEN u.excerpt END AS original,
               CASE WHEN u.excerpt=t.prompt AND v.excerpt=t.answer AND t.answer<>''
                    THEN {prompt} END AS request
        FROM messages u JOIN messages v USING(harness,session,turn)
        LEFT JOIN observed_turns t USING(harness,session,turn)
        {join}
        WHERE u.role='user' AND v.role='assistant'"""


def _earlier_request(db, before, prompt):
    """Worker only. Both messages must predate reservation, in either arrival order."""
    key = _request_key(prompt)
    if key is None:
        return True
    rows = db.execute(f"""SELECT request FROM ({prior_turns_sql(db)})
                          WHERE user_seq<? AND answer_seq<?""", (before, before))
    return any(earlier and _request_key(earlier) == key for earlier, in rows)


_NUMBER = r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)'
_RELATION = rf'([<>]=?|!=|==?)\s*({_NUMBER})'
_MATH_SIGNS = str.maketrans({'−': '-', '×': '*', '÷': '/', '≤': '<=', '≥': '>=', '≠': '!='})
_LITERAL_COUNT = re.compile(
    r'(?:count|посчитай|подсчитай) (?:the )?(?:number of )?(?:characters?|punctuation|spaces?|'
    r'(?:question|exclamation) marks?|commas?|dots?|tabs?|newlines?|'
    r'символ\w*|пробел\w*|(?:вопросительн\w* )?знак\w*|запят\w*|точк\w*)\b', re.I)


def _collision_input(text, key):
    if (not isinstance(text, str) or len(text) >= LEGACY_EXCERPT_LIMIT or '[redacted]' in text
            or learning.prompt_key(text) != key or not _standalone(text)):
        return None
    parts = _request_parts(text)
    if not parts:
        return None
    instruction, data, selector = parts
    if selector is not None:
        # A named selector is data only after resolving it in this document.
        return ('json_field', data), selector.name
    # A request for text output does not make input formatting literal.
    if _SORT.match(instruction):
        if isinstance(data, str):
            data = _sort_data(instruction, data.strip().replace('−', '-'))
        if isinstance(data, tuple):
            numbers = tuple(n.replace(',', '.') for n in data if n)
            if numbers and all(re.fullmatch(_NUMBER, n) for n in numbers):
                return instruction, tuple(map(Decimal, numbers))
        return None
    if not isinstance(data, str):
        return None
    literal = (_LITERAL_COUNT.match(instruction)
               or re.match(r'(?:return (?:the )?(?:exact|literal|verbatim) (?:text|string)|'
                           r'верни (?:точный текст|текст дословно))\b', instruction, re.I))
    # "Inside the quotes" uses the contents. "Including the quotes"
    # makes the delimiters themselves part of the literal input.
    quotes = re.search(r'\b(?:quotes?|quoted|quotation marks?|кавыч\w*)\b', instruction, re.I)
    if literal and (not quotes or re.search(
            r'\b(?:(?:including|with) (?:the )?(?:quotes|quotation marks)|(?:включая|вместе с) кавыч\w*)\b',
            instruction, re.I)):
        return instruction, data
    if literal or re.match(r'(?:translate|переведи)\b', instruction, re.I):
        value = _quoted(data.strip())
        return (instruction, value[1:-1]) if value else None
    selector = re.fullmatch(r'(count case-sensitive occurrences of )(\w+)( in .+)', instruction, re.I)
    if selector:
        return (selector[1], selector[3]), (selector[2], data)
    numeric = data.strip().translate(_MATH_SIGNS)
    if re.match(r'(?:count|посчитай|подсчитай)\b', instruction, re.I):
        condition = re.fullmatch(rf'{_RELATION}\.?', numeric)
        if condition:
            return instruction, (condition[1].replace('==', '='), Decimal(condition[2]))
        if condition := re.fullmatch(rf'count values {_RELATION}', instruction.translate(_MATH_SIGNS), re.I):
            return ('count values', data), (condition[1].replace('==', '='), Decimal(condition[2]))
    if re.match(r'(?:calculate|compute|посчитай|подсчитай)\b', instruction, re.I):
        expression = re.fullmatch(rf'({_NUMBER})(?:\s*([-+*/])\s*({_NUMBER}))?\.?', numeric)
        if expression:
            return instruction, (Decimal(expression[1]), expression[2], expression[3] and Decimal(expression[3]))
    return None


def different_input(prompt, earlier, key):
    """Resolve a word-key collision only with two confirmed inputs for the same task."""
    left, right = _collision_input(prompt, key), _collision_input(earlier, key)
    return bool(left and right and left[0] == right[0] and left[1] != right[1])


def independent_requests(db, config, attempts, *, candidate=None):
    """Recheck the original input of each trial, including receipts from older workers."""
    from scripts.learning_followup_hermes import mirrored_prompts

    if not attempts:
        return True
    records = db.execute("""
        SELECT s.attempt,s.prompt_key,s.profile_stamp,s.dialogue_hash,t.profile_id,t.harness,
               u.excerpt AS prompt,v.excerpt AS answer,m.owner,
               u.excerpt=o.prompt AND v.excerpt=o.answer AND u.case_key=s.prompt_key AS confirmed
        FROM followup_samples s
        JOIN outcome_attempts a ON a.id=s.attempt JOIN outcome_tasks t ON t.id=a.task
        LEFT JOIN messages u ON u.seq=a.user_seq AND u.role='user'
        LEFT JOIN messages v ON v.seq=a.answer_seq AND v.role='assistant'
        LEFT JOIN observed_turns o ON o.harness=u.harness AND o.session=u.session AND o.turn=u.turn
        LEFT JOIN outcome_mirrors m USING(scope_id,profile_id)
        WHERE s.attempt IN (SELECT value FROM json_each(?))""", (json.dumps(attempts),)).fetchall()
    if len(records) != len(attempts):
        return False
    if candidate is not None:
        collisions = {learning.prompt_key(candidate)}
    else:
        words = Counter(r['prompt_key'] for r in records)
        collisions = {key for key, n in words.items() if n > 1}
    checks = []
    originals = mirrored_prompts(db, config, records, checks, collisions)
    seen = {_request_key(candidate)} if candidate is not None else set()
    inputs = defaultdict(list)
    if None in seen:
        return False
    for row in records:
        if row['harness'] == 'hermes':
            text = originals.get(row['attempt'])
        else:
            text = row['prompt']
            if not text or not row['answer'] or _digest(text, row['answer']) != row['dialogue_hash']:
                return False
        if not text or learning.prompt_key(text) != row['prompt_key']:
            return False
        key = _request_key(text)
        if key is None or key in seen:
            return False
        word_key = row['prompt_key']
        if word_key in collisions:
            if row['harness'] != 'hermes' and not row['confirmed']:
                return False
            inputs[word_key].append(text)
        # Admission checks only the incoming request. Reporting checks every pair.
        if candidate is None:
            seen.add(key)
    for word_key, prompts in inputs.items():
        if candidate is not None:
            if not all(different_input(candidate, prompt, word_key) for prompt in prompts):
                return False
        else:
            items = [_collision_input(prompt, word_key) for prompt in prompts]
            if None in items or len(set(items)) != len(items) or len({i[0] for i in items}) != 1:
                return False
    # A previous profile can change during the read of a later profile.
    for check in checks:
        check()
    return True


def request(db, config, sample, held=None, *, rejected=()):
    """Rebuild from the approved original. Never reconstruct from mirrored message stubs."""
    from scripts.learning_followup_hermes import independent_of_mirrors, original_request

    held = held or _protected_examples(config, db)
    if sample['profile_stamp']:
        text = original_request(db, config, sample, held)
    else:
        text = _request(db, config, sample, _turn(db, sample['attempt']), held)
    if not text or learning.prompt_key(text) != sample['prompt_key']:
        return None
    if sample['profile_stamp'] and (_overlap(db, sample['user_seq'], sample['prompt_key'], text)
                                    or _earlier_request(db, sample['answer_seq'], text)):
        return None
    # A delayed answer can belong to a prompt that predates a completed comparison.
    # Check retained word-key collisions even across publication changes.
    previous = [r[0] for r in db.execute("""
        SELECT s.attempt FROM followup_samples s JOIN outcome_attempts a ON s.attempt=a.id
        WHERE ((s.grant_id=? AND s.source_id=? AND s.publication_id=? AND s.status<>'excluded')
               OR s.prompt_key=?)
          AND (s.status='consumed' OR a.user_seq<?)""",
        (sample['grant_id'], sample['source_id'], sample['publication_id'], sample['prompt_key'], sample['user_seq']))
        if r[0] not in rejected]
    if (independent_requests(db, config, previous, candidate=text)
            and independent_of_mirrors(db, config, sample, text)):
        return text
    return None


def pending(db, identity):
    if not _exists(db, 'followup_samples'):
        return []
    return db.execute("""
        SELECT s.*,p.version,p.previous_version,p.opened_ms,p.after_seq,a.client,a.user_seq,a.answer_seq,t.profile_id
        FROM followup_samples s JOIN followup_publications p USING(source_id,publication_id,grant_id)
        JOIN outcome_attempts a ON a.id=s.attempt JOIN outcome_tasks t ON t.id=a.task
        WHERE s.grant_id=? AND s.status IN ('reserved','ready') AND a.user_seq>p.after_seq
          AND s.started_ms>p.opened_ms ORDER BY a.user_seq""", (identity,)).fetchall()


def _decisions(reader, config, identity):
    samples = pending(reader, identity)
    if not samples:
        return None
    held = _protected_examples(config, reader)
    updates = []
    selected = set()
    rejected = set()
    for sample in samples:
        reader.check()
        # A burst before the first worker pass must not consume every later
        # example as evaluation data. Keep one waiting per client and profile.
        key = sample['source_id'], sample['client'], sample['profile_id']
        if key in selected:
            status, reason = 'excluded', 'already_selected'
        elif request(reader, config, sample, held, rejected=rejected):
            selected.add(key)
            status, reason = 'ready', None
        else:
            status, reason = 'excluded', 'unavailable_or_protected'
        if status == 'excluded':
            rejected.add(sample['attempt'])
        if status != sample['status']:
            updates.append((status, reason, sample))
    return updates


def prepare(db, approved, config, identity, unchanged):
    """Rebuild outside the write transaction if another commit overlaps selection."""
    try:
        # A live client can finish two more journal transactions after its
        # answer. Never commit across a change to the protected examples.
        for _ in range(3):
            # Profile checks belong to just this snapshot, including when
            # we confirm readiness without changing any status.
            reader = WorkerInspection(db, approved)
            revision = reader.execute("PRAGMA data_version").fetchone()[0]
            updates = _decisions(reader, config, identity)
            if updates is None:
                return True
            if updates:
                reader.begin_immediate()
            else:
                reader.execute("BEGIN")
            if reader.execute("PRAGMA data_version").fetchone()[0] == revision:
                break
            db.rollback()
        else:
            return False
        reader.require_at_commit(unchanged)
        for status, reason, sample in updates:
            reader.execute("""UPDATE followup_samples SET status=?,reason=?
                              WHERE attempt=? AND status=? AND grant_id=? AND publication_id=?""",
                           (status, reason, sample['attempt'], sample['status'], identity, sample['publication_id']))
            if reason == 'already_selected':
                reader.execute("""UPDATE followup_samples SET session_id=NULL,prompt_key=NULL,answer_key=NULL,
                                  prompt_words=NULL,answer_words=NULL,dialogue_hash=NULL
                                  WHERE attempt=? AND reason='already_selected'""", (sample['attempt'],))
        reader.commit()
        return True
    finally:
        if db.in_transaction:
            db.rollback()
