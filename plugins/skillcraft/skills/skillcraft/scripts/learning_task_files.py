"""Verify two explicit JSON transformations from a live turn's project files."""

from contextlib import ExitStack, contextmanager
from decimal import Decimal
from hashlib import sha256
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
from time import time_ns

from scripts.grade import _row_counts, check_snapshot, row_multiset_digest
from scripts.learning_experience import holdout_resource_guard, protected_file_hashes, protected_file_paths
from scripts.learning_observations import _open_artifact_directories


MAX_PROMPT_CHARS = 2400
MAX_BYTES = 1 << 20
MAX_ROWS = 10_000
MAX_HOLDOUT_FILES = 32
VERSION = 1
DISTINCT = 'json-filter-distinct'
LATEST = 'json-group-max'
_TOKEN = r'[^\W\d]\w{0,31}'
_PATH = r'[\w./-]{1,160}\.json'
_PIECE = re.compile(r'\w[\w.-]{0,62}')
# Match the entire request, including the permitted method and reply clauses.
# Punctuation inside backticks is intentionally outside these forms.
_METHOD = r' using one standalone jq command with redirection'
_FILTER_TRAILER = (
    r'(?: Use exactly one shell tool invocation for this job\.'
    r' An independent checker validates the output\.'
    r' Do not call additional tools or read the result after the command\.)?'
    r'(?: Return a sentence summarizing the method and output path\.)?'
)
_LEDGER_TRAILER = (
    r'(?: Use one standalone jq command with the input file and output redirection, for this transformation\.)?'
    rf'(?: The array contains numeric (?P<numeric>{_TOKEN}(?:, {_TOKEN}){{0,5}} and {_TOKEN}) fields\.)?'
    r'(?: Use exactly one shell tool call\. Do not invoke any other tools before or after it\.)?'
    r'(?: Return a single short sentence naming the ledger, method and output filename\.)?'
)


def _slot(name, expression=_TOKEN):
    # Quotes must be balanced. Preserve spelling and case for fields and paths.
    return rf"""(?P<{name}_quote>["'`]?)(?P<{name}>{expression})(?P={name}_quote)"""


def _request_forms(select_en, select_ru):
    """Compose the source, operation and destination without dropping extra clauses."""
    src, dst = _slot('src', _PATH), _slot('dst', _PATH)
    clauses = (
        (rf'(?:From|Read (?:the )?JSON array from) {src}[,.]? ', select_en,
         rf'(?:Save|Write) (?:the )?(?:result as a |resulting )?JSON array (?:in|to) {dst}'),
        (rf'(?:Из (?:файла )?|Прочитай JSON-массив из ){src}[,.]? ', select_ru,
         rf'(?:Сохрани|Запиши) (?:полученный )?JSON-массив в {dst}'),
        (rf'(?:Из (?:файла )?|Прочитай JSON-массив из ){src}[,.]? ', select_ru,
         rf'(?:Сохрани|Запиши) результат в {dst} в виде JSON-массива'),
    )
    for source, operation, destination in clauses:
        yield re.compile(rf'{source}{operation}\. {destination}\.?', re.IGNORECASE)


_FILTER_FORMS = tuple(map(re.compile, (
    rf'List (?P<label>{_TOKEN}) check (?P<plural>{_TOKEN}) for (?P<subject>[\w-]{{1,32}})\.'
    rf' Input (?P<src>{_PATH}) is a JSON array with (?P<field>{_TOKEN}) and (?P<where>{_TOKEN}) fields\.'
    rf' Write a JSON array of distinct (?P=plural) with (?P=where) exactly (?P<value>{_TOKEN})'
    rf' to (?P<dst>{_PATH})(?:{_METHOD})?\.{_FILTER_TRAILER}',
    rf'Read the JSON array from (?P<src>{_PATH})\. Write a JSON array of distinct values of'
    rf' "(?P<field>{_TOKEN})" for rows with "(?P<where>{_TOKEN})" exactly "(?P<value>{_TOKEN})"'
    rf' to (?P<dst>{_PATH})\.',
    rf'Прочитай JSON-массив из (?P<src>{_PATH})\. Запиши в (?P<dst>{_PATH}) JSON-массив'
    rf' уникальных значений поля "(?P<field>{_TOKEN})" из записей, где поле "(?P<where>{_TOKEN})"'
    rf' равно "(?P<value>{_TOKEN})"\.',
)))
_FILTER_FORMS += tuple(_request_forms(
    rf'(?:extract|list|select) (?:unique|distinct) values of {_slot("field")} where {_slot("where")} '
    rf'(?:==?|equals|is exactly) {_slot("value")}',
    rf'(?:выбери|собери|получи) уникальные значения (?:поля )?{_slot("field")},? где (?:поле )?{_slot("where")} '
    rf'(?:==?|равно) {_slot("value")}',
))
_MAX_FORMS = tuple(map(re.compile, (
    rf'Consolidate the (?P<subject>[\w-]{{1,32}}) stock ledger from (?P<src>{_PATH})\.'
    rf' For every (?P<field>{_TOKEN}) keep the whole row with the greatest numeric (?P<rank>{_TOKEN}),'
    rf' regardless of file order\. Write the resulting JSON array to (?P<dst>{_PATH})\.{_LEDGER_TRAILER}',
    rf'Read the JSON array from (?P<src>{_PATH})\. For each "(?P<field>{_TOKEN})" keep the whole row'
    rf' with the greatest numeric "(?P<rank>{_TOKEN})", regardless of file order\.'
    rf' Write the resulting JSON array to (?P<dst>{_PATH})\.',
    rf'Прочитай JSON-массив из (?P<src>{_PATH})\. Для каждого значения поля "(?P<field>{_TOKEN})"'
    rf' оставь целиком запись с максимальным числовым значением поля "(?P<rank>{_TOKEN})",'
    rf' независимо от порядка записей\. Запиши полученный JSON-массив в (?P<dst>{_PATH})\.',
)))
_MAX_FORMS += tuple(_request_forms(
    rf'for each {_slot("field")},? keep the (?:entire|whole) row with the (?:highest|greatest|maximum) '
    rf'numeric {_slot("rank")}(?:, regardless of file order)?',
    rf'для каждого (?:значения поля )?{_slot("field")},? оставь (?:целую строку|целиком запись) '
    rf'с максимальным числовым (?:значением поля )?{_slot("rank")}(?:, независимо от порядка записей)?',
))


class _Unverified(ValueError):
    """A reason suitable for storage with the outcome."""


def _relative(value):
    if (not isinstance(value, str) or not re.fullmatch(_PATH, value)
            or len(value.split('/')) > 8 or not all(_PIECE.fullmatch(part) for part in value.split('/'))):
        raise _Unverified('Task files need plain JSON paths within the project')
    return PurePosixPath(value)


def _parse(prompt):
    if not isinstance(prompt, str) or len(prompt) > MAX_PROMPT_CHARS:
        return None
    # Ignore ordinary wrapping and spacing, but preserve all words and punctuation.
    prompt = re.sub(r'[ \t\r\n]+', ' ', prompt).strip(' ')
    for operation, forms in ((DISTINCT, _FILTER_FORMS), (LATEST, _MAX_FORMS)):
        for form in forms:
            if not (match := form.fullmatch(prompt)):
                continue
            parts = match.groupdict()
            src = _relative(parts['src'])
            dst = _relative(parts['dst'])
            if src == dst or ('subject' in parts and parts['subject'] != src.stem):
                return None
            if operation == DISTINCT:
                if (parts.get('value_quote') == '' or 'plural' in parts) and parts['value'].lower() in {
                        'true', 'false', 'null'}:
                    return None  # Do not silently convert a possible JSON literal to a string.
                if 'plural' in parts and (parts['plural'] != parts['field'] + 's'
                                          or parts['label'] != parts['value']):
                    return None
                fields = [parts['field'], parts['where'], parts['value']]
            else:
                fields = [parts['field'], parts['rank']]
            numeric = sorted(set(re.split(r', | and ', parts['numeric']))) if parts.get('numeric') else []
            if fields[0] == fields[1]:
                return None
            return {'operation': operation, 'fields': fields, 'numeric_fields': numeric,
                    'input_path': src.as_posix(), 'output_path': dst.as_posix()}
    return None


def _requirement(operation, fields, numeric):
    if operation == DISTINCT:
        field, where, value = fields
        return f'The JSON array contains each {field} exactly once from rows whose {where} equals "{value}".'
    field, rank = fields
    rule = f'The JSON array contains the whole row with the greatest numeric {rank} for each {field}.'
    if numeric:
        rule += f' The source rows have numeric fields {", ".join(numeric)}.'
    return rule


def _identity(data):
    return [data.st_dev, data.st_ino]


@contextmanager
def _project(root):
    if (not root.is_absolute() or '..' in root.parts or os.open not in os.supports_dir_fd
            or not hasattr(os, 'O_NOFOLLOW') or not hasattr(os, 'O_DIRECTORY')):
        raise _Unverified('Task files need a pinned project directory')
    with ExitStack() as descriptors:
        fd = _open_artifact_directories(root.parts, descriptors)
        identity = _identity(os.fstat(fd))
        yield fd, identity
        current = _open_artifact_directories(root.parts, descriptors)
        if _identity(os.fstat(current)) != identity:
            raise _Unverified('Project directory changed during task inspection')


def _signature(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
        raise _Unverified('Task files need bounded, singly linked regular files')
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _state(root_fd, path):
    with ExitStack() as descriptors:
        try:
            parent = _open_artifact_directories(path.parts[:-1], descriptors, root_fd)
            return _signature(os.stat(path.name, follow_symlinks=False, dir_fd=parent))
        except FileNotFoundError:
            return None


def _read(root_fd, path):
    with ExitStack() as descriptors:
        parent = _open_artifact_directories(path.parts[:-1], descriptors, root_fd)
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(fd, 'rb') as stream:
            before = _signature(os.fstat(fd))
            contents = stream.read(before[2] + 1)
            if (len(contents) != before[2] or _signature(os.fstat(fd)) != before
                    or _state(root_fd, path) != before):
                raise _Unverified('Task file changed during inspection')
        return contents, before


def _json_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise _Unverified('Task JSON contains duplicate object keys')
    return value


def _json_float(literal):
    value = float(literal)
    exact = Decimal(literal)
    if not math.isfinite(value) or exact != Decimal(str(value)):
        raise _Unverified('Task JSON number cannot be compared exactly')
    return int(exact) if value.is_integer() else value


def _decode(contents):
    value = json.loads(contents.decode('utf-8'), object_pairs_hook=_json_object,
                       parse_float=_json_float, parse_constant=_json_float)
    if not isinstance(value, list) or len(value) > MAX_ROWS:
        raise _Unverified('Task JSON must be a bounded array')
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > 20:
            raise _Unverified('Task JSON is nested too deeply')
        if isinstance(item, dict):
            stack.extend((entry, depth + 1) for entry in item.values())
        elif isinstance(item, list):
            stack.extend((entry, depth + 1) for entry in item)
    return value


def _number(value):
    return type(value) in {int, float}


def _atom(value):
    return value is None or type(value) in {str, int, float, bool}


def _data_digest(rows):
    # Top-level order cannot make a second independent input for these operations.
    return row_multiset_digest(_row_counts(rows))


def _expected(rows, operation, fields, numeric):
    if not rows or any(not isinstance(row, dict) for row in rows):
        raise _Unverified('Task input needs an array of records')
    if operation == DISTINCT:
        field, where, value = fields
        if any(not _atom(row[field]) or not isinstance(row[where], str) for row in rows):
            raise _Unverified('Task filter needs scalar values and a text condition field')
        unique = {}
        for row in rows:
            if row[where] == value:
                key = json.dumps(row[field], ensure_ascii=False)
                unique.setdefault(key, row[field])
        return list(unique.values())
    field, rank = fields
    selected = {}
    tied = set()
    for row in rows:
        key, weight = row[field], row[rank]
        if (type(key) not in {str, int, float} or not _number(weight)
                or any(not _number(row[name]) for name in numeric)):
            raise _Unverified('Task maximum needs an unambiguous group key and numeric ranking field')
        if key not in selected or weight > selected[key][rank]:
            selected[key] = row
            tied.discard(key)
        elif weight == selected[key][rank] and _row_counts([row]) != _row_counts([selected[key]]):
            tied.add(key)
    if tied:
        raise _Unverified('Task input has tied maxima without a tie rule')
    return list(selected.values())


def _check_holdout(config, root_fd, *files):
    root = Path(config['root'])
    paths = protected_file_paths(config)
    if len(paths) > MAX_HOLDOUT_FILES:
        raise _Unverified('Too many protected files to check for task overlap')
    hashes = protected_file_hashes(config)
    if any(root / p in paths or (saved is not None and sha256(saved).hexdigest() in hashes)
           for p, saved, _ in files):
        raise _Unverified('Task overlaps an approved holdout file')
    identities = {digest for _, _, digest in files if digest}
    # Covered fixtures may lack declared row-level checks. Also reject complete
    # JSON array copies with changed whitespace, ordering or filenames.
    for path in paths:
        relative = PurePosixPath(path.relative_to(root))
        if '..' in relative.parts or len(relative.parts) > 20:
            raise _Unverified('Could not check the approved holdout files')
        saved, _ = _read(root_fd, relative)
        if sha256(saved).hexdigest() not in hashes:
            raise _Unverified('Approved holdout file changed')
        try:
            digest = _data_digest(_decode(saved))
        except (ValueError, UnicodeError, RecursionError):
            continue
        if digest in identities:
            raise _Unverified('Task shares JSON data with an approved holdout file')
    if paths:
        protected = holdout_resource_guard(config)
        if any(protected(root / p, saved) for p, saved, _ in files):
            raise _Unverified('Task overlaps an approved holdout file')


def capture(config, prompt):
    """Capture a bounded, JSON-safe input pin for a supported complete request."""
    try:
        if not (request := _parse(prompt)):
            return None
        src, dst = (PurePosixPath(request[key]) for key in ('input_path', 'output_path'))
        root = Path(config['root'])
        started = time_ns()
        with _project(root) as (root_fd, root_id):
            if _state(root_fd, dst) is not None:
                return None
            saved, signature = _read(root_fd, src)
            rows = _decode(saved)
            operation, fields, numeric = (request[key] for key in ('operation', 'fields', 'numeric_fields'))
            _expected(rows, operation, fields, numeric)
            _check_holdout(config, root_fd, (src, saved, _data_digest(rows)), (dst, None, None))
            if _state(root_fd, src) != signature or _state(root_fd, dst) is not None:
                return None
        return {**request, 'version': VERSION, 'root_id': root_id, 'started_ns': started,
                'input_signature': signature, 'input_bytes': sha256(saved).hexdigest(),
                'requirement': _requirement(operation, fields, numeric)}
    except (AttributeError, KeyError, OSError, TypeError, ValueError, RecursionError):
        return None


def report_requirement(instruction):
    """Match a complete verifiable requirement, never a keyword in a longer rule."""
    from scripts.learning_journal import _digest

    match = re.fullmatch(
        r'(?:(?:always )?(?:also|additionally) (?:include|add|append) (?:the )?(?:number|count) of '
        r'([\w -]+?)(?: in (?:the )?(?:report|answer|summary|response))?|'
        r'(?:всегда )?(?:также|дополнительно) (?:включай|добавляй) (?:число|количество) '
        r'([\w -]+?)(?: в (?:отч[её]т|ответ|сводку))?)\.?', instruction.casefold())
    if match:
        return _digest('count', match[1] or match[2])
    if re.fullmatch(
            r'(?:(?:always )?(?:also )?(?:preserve|keep|retain) (?:all )?(?:duplicate|repeated) rows'
            r'(?: in (?:the )?(?:json )?(?:report|output))?|'
            r'(?:всегда )?(?:также )?сохраняй (?:все )?(?:повторяющиеся строки|дубликаты строк)'
            r'(?: в (?:json-)?(?:отч[её]те|результате))?)\.?', instruction.casefold()):
        return _digest('preserve', 'repeated_rows')


def reported_count(prompt, answer, counts, output):
    """Only a labelled, unambiguous report of a value computed by the file verifier."""
    from scripts.learning_journal import _digest

    body, _, line = answer.strip().rpartition('\n')
    if body and not any(sha256(text.encode()).hexdigest() == output for text in (body, body + '\n')):
        return None
    match = re.fullmatch(r'([\w -]+):[ \t]*([0-9]+)\.?', line.casefold())
    if not match:
        return None
    label, value = match.groups()
    if label.endswith(' checks') and not _FILTER_FORMS[0].fullmatch(re.sub(r'[ \t\r\n]+', ' ', prompt).strip()):
        return None
    if label in counts and str(counts[label]) == value:
        return _digest('count', label)


def verify(config, snapshot, *, counts=None):
    """Recompute the required result from the pinned input and validate final bytes."""
    try:
        src, dst = (_relative(snapshot[key]) for key in ('input_path', 'output_path'))
        operation, fields, numeric = (snapshot[key] for key in ('operation', 'fields', 'numeric_fields'))
        width = {DISTINCT: 3, LATEST: 2}.get(operation)
        if (snapshot['version'] != VERSION or not width or src == dst or not isinstance(fields, list)
                or len(fields) != width or fields[0] == fields[1] or not isinstance(numeric, list)
                or len(numeric) > 7 or (operation == DISTINCT and numeric)
                or not all(isinstance(item, str) and re.fullmatch(_TOKEN, item) for item in fields + numeric)):
            raise _Unverified('Task input snapshot is invalid')
        with _project(Path(config['root'])) as (root_fd, root_id):
            if root_id != snapshot['root_id']:
                raise _Unverified('Project directory differs from the start of the task')
            saved, signature = _read(root_fd, src)
            if signature != snapshot['input_signature'] or sha256(saved).hexdigest() != snapshot['input_bytes']:
                raise _Unverified('Task input changed after the start of the task')
            output, result_signature = _read(root_fd, dst)
            if result_signature[-1] < snapshot['started_ns']:
                raise _Unverified('Task output predates the start of the task')
            rows = _decode(saved)
            actual = _decode(output)
            input_digest = _data_digest(rows)
            _check_holdout(config, root_fd, (src, saved, input_digest), (dst, output, _data_digest(actual)))
            expected = _expected(rows, operation, fields, numeric)
            check = {'type': 'json_multiset_equals', 'text': 'Requested JSON data matches', 'file': 'output',
                     'value': expected}
            canonical_output = json.dumps(actual, ensure_ascii=False).encode('utf-8')
            if not check_snapshot(check, canonical_output)['passed']:
                raise _Unverified('Final JSON does not match the requested transformation')
            if _state(root_fd, src) != signature or _state(root_fd, dst) != result_signature:
                raise _Unverified('Task files changed during verification')
        family = sha256(json.dumps([operation, fields, numeric], separators=(',', ':')).encode()).hexdigest()
        if counts is not None:
            counts.update({'input rows': len(rows), 'output rows': len(actual),
                           'входных строк': len(rows), 'выходных строк': len(actual)})
            if operation == DISTINCT:
                # Count the selected input rows before deduplication.
                _, where, value = fields
                selected = sum(row[where] == value for row in rows)
                counts.update({'matching rows': selected, 'selected rows': selected,
                               'отобранных строк': selected, value.casefold() + ' checks': selected})
        return {'input': input_digest, 'output': sha256(output).hexdigest(), 'family': family,
                'topic': f'{operation}-{family[:12]}', 'checks': [_requirement(operation, fields, numeric)]}
    except _Unverified:
        raise
    except (AttributeError, KeyError, OSError, TypeError, ValueError, RecursionError):
        raise ValueError('Could not verify the task JSON files') from None
