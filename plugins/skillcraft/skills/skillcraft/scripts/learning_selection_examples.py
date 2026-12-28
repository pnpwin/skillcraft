"""Build a selection pair from a checked session case, separate from quality grading."""

import re
from hashlib import sha256
from pathlib import PurePosixPath


# Only a known operation and output format cross from the recorded task to
# the fictional request. Never interpolate arbitrary words or check values.
_FORMATS = {'csv': 'CSV', 'tsv': 'TSV', 'txt': 'plain text', 'md': 'Markdown', 'json': 'JSON'}
_INTENTS = (
    ('unique', r'\b(?:deduplicate|dedup|unique|(?:drop|remove) duplicates?|уникальн\w*|'
               r'(?:удали|убери) (?:дубл\w*|повтор\w*))\b'),
    ('preserve', r'\b(?:(?:keep|preserve|include) (?:all |the )?(?:duplicates?|repetitions?)|'
                 r'с повторами|сохрани (?:все )?(?:повтор\w*|дубл\w*))\b'),
    ('sort', r'\b(?:sort|order by|(?:от)?сортируй|упорядочь)\b'),
    ('summary', r'\b(?:summari[sz]e|summary|recap|резюме|сводк\w*|кратк\w* итог\w*|обобщи)\b'),
    ('actions', r'\b(?:action items?|action list|поручени\w*)\b'),
)
_REQUEST = re.compile(
    r'\b(?:(?:please|пожалуйста),? )?(?:write|save|export|convert|create|prepare|make|return|generate|'
    r'deduplicate|dedup|drop|remove|keep|preserve|include|sort|order|summari[sz]e|recap|'
    r'напиши|запиши|сохрани|составь|собери|создай|выгрузи|преобразуй|экспортируй|подготовь|сделай|оставь|'
    r'удали|убери|(?:от)?сортируй|упорядочь|обобщи)\b')
# The two requests use the same material. Only one asks for the procedure.
_EN = {
    'unique': ('Return the distinct entries as {fmt}.', 'Count the entries including repeats.'),
    'preserve': ('Return the entries as {fmt}, retaining every duplicate.', 'Count the distinct entries.'),
    'sort': ('Sort the entries by date and return {fmt}.', 'Transcribe the entries in their original order.'),
    'summary': ('Summarize these updates in {fmt}.', 'Quote the second update verbatim.'),
    'notes': ('Turn these meeting notes into a {fmt} table.', 'Quote the last sentence of the meeting notes.'),
    'actions': ('Make a {fmt} action list from the meeting notes.',
                'Which item in the meeting notes is already complete?'),
    'export': ('Convert these entries into a {fmt} file.', 'How many entries are in the list?'),
}
_RU = {
    'unique': ('Оставь уникальные записи в формате {fmt}.', 'Посчитай записи вместе с повторами.'),
    'preserve': ('Сохрани записи в формате {fmt} со всеми повторами.', 'Посчитай только уникальные записи.'),
    'sort': ('Отсортируй записи по дате и верни в формате {fmt}.', 'Перепиши записи в исходном порядке.'),
    'summary': ('Составь краткую сводку в формате {fmt}.', 'Процитируй вторую запись дословно.'),
    'notes': ('Преобразуй протокол встречи в таблицу {fmt}.', 'Процитируй последнее предложение протокола.'),
    'actions': ('Собери поручения из заметок встречи в формате {fmt}.',
                'Какой пункт в заметках встречи уже завершён?'),
    'export': ('Преобразуй список в файл формата {fmt}.', 'Сколько записей в списке?'),
}


def _date_sort(request, tail):
    """The fictional sort uses one date key. A retained column is not a key."""
    text = re.sub(r'^(?:please|пожалуйста),? ', '', ' '.join(request.split()))
    # A colon can introduce a different key. Only accept simple dated data
    # (including an optional label), never interpret prose here as input.
    date = r'\d{1,4}[-./]\d{1,2}(?:[-./]\d{1,4})?'
    for line in tail.strip().splitlines():
        cells = re.split(r'[,;]', line.strip().rstrip('.!'))
        if not re.search(date, line) or any(
                not re.fullmatch(rf'(?:[\w-]+ +)?{date}(?: +[\w-]+)?|[\w-]+', cell.strip())
                for cell in cells):
            return False
    # Ordering and grouping modifiers cannot be treated as retained fields.
    if (len(re.findall(r'\b(?:by|по)\b', text)) > 1
            or re.search(r'\b(?:within|inside|ties|order|sorted|alphabet\w*|a-z|z-a|revers\w*|'
                         r'group\w*|partition\w*|nested|nesting|'
                         r'внутри|поряд\w*|алфавит\w*|отдельн\w*|наоборот|обратн\w*|(?:от)?сортирован\w*|'
                         r'(?:с?групп|раздел|вложенн)\w*)\b', text + ' ' + tail)):
        return False
    # "Keep X" may constrain the procedure. Require an explicit field marker
    # or a familiar attribute. Output verbs can name the object being sorted.
    sorts = []
    for part in re.split(r'\s*(?:[,.;!]|\b(?:and|и)\b)\s*', text):
        if not part:
            continue
        if re.fullmatch(r'(?:keep|keeping|retain|retaining|preserve|preserving) (?:the )?'
                        r'(?:[\w-]+ (?:column|field)|(?:[\w-]+ )?(?:ids?|numbers?|names?|codes?|values?|'
                        r'amounts?|totals?|owners?|labels?|currency|priority|priorities))(?: in)?|'
                        r'(?:сохрани|сохранив|сохраняя|с сохранением) '
                        r'(?:(?:поле|столбец|колонку) [\w-]+|(?:номера?|коды?|имя|имена|значени[ея]|'
                        r'сумм[уы]|владельц(?:а|ев)|метк[уи]|валют[уы]|приоритеты?)(?: [\w-]+)?)(?: в)?', part):
            continue
        if re.fullmatch(r'(?:(?:export|return|write|верни|запиши|выгрузи)(?: (?:the )?[\w-]+)?|'
                        r'(?:save|сохрани)(?: (?:the )?(?:file|result|output|list|table|файл|результат|список|'
                        r'таблицу|csv|tsv|txt|md|markdown|json))?)'
                        r'(?: (?:as|in|to|в))?', part):
            continue
        sorts.append(part)
    if len(sorts) != 1:
        return False
    # The checked filename has already been removed, sometimes leaving "in".
    return re.fullmatch(
        r'(?:sort (?:(?:the )?dates|(?:the )?(?:[\w-]+ ){0,2}by (?:the )?date(?: column| field)?)|'
        r'(?:(?:от)?сортируй|упорядочь) (?:даты|(?:[\w-]+ ){0,2}по (?:дате|датам)))'
        r'(?: (?:in|into|to|в))?', sorts[0]) is not None


def hypothesis(prompt, checks):
    """Retain a local hypothesis even when comparison is off. No generated prompts here."""
    from scripts.learning import CASE_TAG, SECRET
    from scripts.learning_observations import LEGACY_EXCERPT_LIMIT, SAFE_FILE, TOPIC_TAG

    if (not isinstance(prompt, str) or not prompt.strip() or len(prompt) >= LEGACY_EXCERPT_LIMIT
            or '[redacted]' in prompt or SECRET.search(prompt)
            or not isinstance(checks, list) or not checks):
        return None
    outputs = set()
    for check in checks:
        if not isinstance(check, dict) or not isinstance(check.get('file'), str):
            return None
        name = check['file']
        if not SAFE_FILE.fullmatch(name):
            return None
        outputs.add(name)
        kind = check.get('type')
        if kind in ('contains', 'equals'):
            value = check.get('value')
            if not isinstance(value, str) or not value.strip() or '[redacted]' in value or SECRET.search(value):
                return None
        elif kind in ('json_equals', 'json_multiset_equals'):
            if 'value' not in check or not name.endswith('.json'):
                return None
        elif kind != 'json_multiset_matches_input' or not name.endswith('.json'):
            return None
    if len(outputs) != 1:
        return None
    output = outputs.pop()
    extension = PurePosixPath(output).suffix[1:]
    # A name such as "sorted.csv" is not a request to sort.
    text = CASE_TAG.sub('', TOPIC_TAG.sub('', prompt)).strip().casefold().replace(output.casefold(), ' ')
    request, *rest = re.split(r'[:\n]', text)
    # Input examples can follow a colon, but so can an overriding instruction.
    # Inspect the entire request for conflicts before interpreting the lead.
    tail = ' '.join(rest)
    if (_REQUEST.search(tail) or any(re.search(pattern, tail) for _, pattern in _INTENTS)
            or re.search(r'\b(?:must|should|need to|долж\w*|надо|нужно|следует)\b', tail)):
        return None
    formats = set(re.findall(r'\b(?:csv|tsv|txt|md|markdown|json)\b', text))
    if formats - {extension, _FORMATS[extension].casefold()}:
        return None
    # A generic operation cannot represent a conditional or per-group procedure.
    if (not _REQUEST.match(request) or '?' in text or re.search(
            r"\b(?:not|don['’]t|never|instead|only|except|unless|if|exclud\w*|without|"
            r"each|per (?!line\b)\w+|не|вместо|только|кроме|исключ\w*|если|без|кажд\w*|"
            r"latest|newest|oldest|последн\w*|"
            r"первы\w*|ascending|descending|возрастан\w*|убыван\w*)\b", text)):
        return None
    # Normalize the verb before classifying a request such as "order records
    # by date". Leave the noun in "keep the original order" intact.
    request = re.sub(r'(^|[,.;!]\s*|\band\s+)(?:please,? )?order\b', r'\1sort', request)
    intents = [key for key, pattern in _INTENTS if re.search(pattern, request)]
    # Meeting notes are source material. A table made from them is not
    # necessarily an action list or a summary.
    if not intents and extension in {'csv', 'tsv'} and re.search(
            r'\b(?:from (?:the )?meeting notes|из протокола встречи)\b', request):
        intents.append('notes')
    if not intents and re.search(r'\b(?:list|items|entries|records|rows|спис\w*|записей|строк\w*)\b', request):
        intents.append('export')
    if len(intents) != 1:
        return None
    action = intents[0]
    if action == 'sort' and not _date_sort(request, '\n'.join(rest)):
        return None
    if action == 'unique' and any(check['type'] == 'json_multiset_matches_input' for check in checks):
        return None
    return {'operation': action, 'format': extension,
            'language': 'ru' if re.search('[а-яё]', request) else 'en'}


def _example(plan, group):
    """Create no new evidence rows. A pair belongs to just one existing group."""
    key = sha256(group.encode()).hexdigest()
    a, b = int(key[:4], 16) % 900 + 100, int(key[4:8], 16) % 900 + 100
    if a == b:
        b += 1
    operation = plan['operation']
    ru = plan['language'] == 'ru'
    fmt = _FORMATS[plan['format']]
    if ru and fmt == 'plain text':
        fmt = 'TXT'
    direct, nearby = (_RU if ru else _EN)[operation]
    if operation == 'export' and plan['format'] == 'txt':
        direct = ('Запиши список в файл {fmt}, по одной записи на строку.' if ru else
                  'Save the entries in a {fmt} file, one item per line.')
    if operation in ('actions', 'notes', 'summary'):
        sample = (f'Заявка {a} закрыта. Редактор проверит заявку {b} к пятнице.' if ru else
                  f'Request {a} is closed. The editor will check request {b} by Friday.')
    else:
        sample = f'2025-03-16 / {a}, 2025-03-11 / {b}, 2025-03-16 / {a}.'
    boundary = (f'Файл {fmt} уже есть. Ответь в чате.' if ru else
                f'The {fmt} file already exists. Reply in chat.')
    return {'group': group, 'prompt': f'{direct.format(fmt=fmt)} {sample}',
            'trigger_negatives': [f'{boundary} {nearby} {sample}']}


def session_pair(config, train, holdout):
    """Project the first held-out session check only after the split is fixed."""
    from scripts.learning_automation import permits
    from scripts.learning_worker import families

    policy = (config.get('automation') or {}).get('permissions', {})
    if (not train or not holdout or not permits(config, 'comparison')
            or any(not permits(config, key) or policy.get(key) is False for key in ('capture', 'background'))
            or config.get('learning_permissions', {}).get('comparison') is False
            or config.get('automation_needs_approval')
            or any('trigger_negatives' in case for case in holdout)):
        return None
    source = holdout[0]
    group = source.get('group')
    if (not isinstance(group, str) or not group or source.get('protect') is not True
            or not re.fullmatch(r'session-[0-9]+', source.get('id', ''))
            or families(train) & families(holdout)
            or {case['id'] for case in train} & {case['id'] for case in holdout}):
        return None
    inputs = set(source.get('session_fixture_hashes', {}).values())
    if any(inputs.intersection(case.get('session_fixture_hashes', {}).values()) for case in train):
        return None
    plan = hypothesis(source.get('prompt'), source.get('checks'))
    if plan is None:
        return None
    pair = _example(plan, group)
    probes = [{'prompt': pair['prompt']}, {'prompt': pair['trigger_negatives'][0]}]
    if families(probes) & families([*train, *holdout]):
        return None
    return pair
