"""Diagnostic evidence from an already executed, explicitly named unittest."""

import ast
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
from time import time_ns

from scripts.learning_native_inspection import (
    SHELL_FLAGS, SHELLS, _ordered_commands, _shell_words, _successful_scoped_command,
)
from scripts.learning_task_files import _check_holdout, _project, _read, _state


VERSION = 1
_ID = r'[A-Za-z_][A-Za-z_0-9]{0,62}'
_TEST = re.compile(rf'(?:{_ID}\.){{2,8}}test_[A-Za-z_0-9]{{1,58}}')
_PATH = re.compile(r'[\w-][\w./-]{0,159}\.py')
_PYTHON = re.compile(r'python(?:3(?:\.\d{1,2})?)?')
_CAPTURE_ERRORS = (AttributeError, KeyError, OSError, SyntaxError, TypeError, ValueError, RecursionError)


def _path(raw):
    if (not _PATH.fullmatch(raw) or len(raw.split('/')) > 8
            or not all(re.fullmatch(r'[\w-][\w.-]{0,62}', part) for part in raw.split('/'))):
        raise ValueError('Unittest evidence requires plain Python paths within the project')
    return PurePosixPath(raw)


def _test_file(test_id):
    if not _TEST.fullmatch(test_id):
        raise ValueError('Unittest evidence requires one exact method identifier')
    module, _, _ = test_id.rsplit('.', 2)
    return _path(module.replace('.', '/') + '.py')


def _request(prompt):
    if not isinstance(prompt, str) or len(prompt) > 4000:
        return None
    ids = set(re.findall(rf'(?<![\w.]){_TEST.pattern}(?![\w]|\.\w)', prompt))
    if len(ids) != 1:
        return None
    test_id = ids.pop()
    test_file = _test_file(test_id)
    paths = {_path(part) for part in re.findall(rf'(?<![\w./-]){_PATH.pattern}(?![\w/-]|\.\w)', prompt)}
    paths.discard(test_file)
    if len(paths) != 1:
        return None
    return test_id, test_file, paths.pop()


def _has_method(source, test_id):
    _, class_name, method = test_id.rsplit('.', 2)
    classes = [item for item in ast.parse(source).body
               if isinstance(item, ast.ClassDef) and item.name == class_name]
    return len(classes) == 1 and sum(
        isinstance(node, ast.FunctionDef) and node.name == method for node in classes[0].body
    ) == 1


def capture(config, prompt):
    """Pin the named test and the explicitly mentioned source file at turn start."""
    try:
        if not (request := _request(prompt)):
            return None
        test_id, test, source = request
        started = time_ns()
        with _project(Path(config['root'])) as (root_fd, root_id):
            test_data, test_state = _read(root_fd, test)
            source_data, source_state = _read(root_fd, source)
            _check_holdout(config, root_fd, (test, test_data, None), (source, source_data, None))
            if (not _has_method(test_data, test_id) or _state(root_fd, test) != test_state
                    or _state(root_fd, source) != source_state):
                return None
        return {'operation': 'native-test', 'version': VERSION, 'test_id': test_id,
                'input_path': test.as_posix(), 'output_path': source.as_posix(), 'root_id': root_id,
                'started_ns': started, 'test_signature': test_state,
                'test_before': sha256(test_data).hexdigest(), 'source_before': sha256(source_data).hexdigest(),
                'requirement': f'Check the named unittest method {test_id} after changing the target source.'}
    except _CAPTURE_ERRORS:
        return None


@contextmanager
def _changed_source(config, snapshot, *, protect=True):
    try:
        test = _path(snapshot['input_path'])
        source = _path(snapshot['output_path'])
        if (snapshot['operation'] != 'native-test' or snapshot['version'] != VERSION
                or test == source or test != _test_file(snapshot['test_id'])):
            raise ValueError
        with _project(Path(config['root'])) as (root_fd, root_id):
            if root_id != snapshot['root_id']:
                raise ValueError
            test_data, test_state = _read(root_fd, test)
            source_data, source_state = _read(root_fd, source)
            test_digest, source_digest = sha256(test_data).hexdigest(), sha256(source_data).hexdigest()
            if (test_state != snapshot['test_signature'] or test_digest != snapshot['test_before']
                    or source_digest == snapshot['source_before'] or source_state[-1] < snapshot['started_ns']):
                raise ValueError
            if protect:
                _check_holdout(config, root_fd, (test, test_data, None), (source, source_data, None))
            yield source_state[-1], source_digest
            if _state(root_fd, test) != test_state or _state(root_fd, source) != source_state:
                raise ValueError
    except _CAPTURE_ERRORS:
        raise ValueError('Could not pin an unchanged unittest and a changed source version') from None


def _facts(snapshot, digest):
    family = sha256(json.dumps(['native-unittest', snapshot['test_id']], separators=(',', ':')).encode()).hexdigest()
    before = sha256((snapshot['test_before'] + snapshot['source_before']).encode()).hexdigest()
    return {'input': before, 'output': digest, 'family': family, 'topic': f'native-unittest-{family[:12]}',
            'checks': ['The named test file stayed unchanged and the target source bytes changed.'],
            'draft_only': True}


def verify(config, snapshot):
    """Read the exact final source version without attributing it to a process."""
    with _changed_source(config, snapshot) as (_, digest):
        return _facts(snapshot, digest)


def _unittest(command, test_id):
    if isinstance(command, str):
        argv = _shell_words(command)
    elif len(command) == 3 and command[0] in SHELLS and command[1] in SHELL_FLAGS:
        argv = _shell_words(command[2])
    else:
        argv = command
    if not argv or not _PYTHON.fullmatch(PurePosixPath(argv[0]).name):
        return None
    args = argv[1:]
    if args[:1] == ['-B']:
        args = args[1:]
    if args[:2] != ['-m', 'unittest']:
        return None
    if args[2:] not in (['-v', test_id], ['--verbose', test_id], [test_id, '-v'], [test_id, '--verbose']):
        return None
    return argv[0]


def _test_result(test_id, command):
    output = command['output']
    if not 0 < len(output) <= 512:
        return None
    truncated = command.get('output_truncated', len(output) == 512) is True
    method = test_id.rsplit('.', 1)[-1]
    description = re.escape(f'{method} ({test_id})')
    rows = re.findall(rf'^{description} \.\.\. (ok|FAIL|ERROR|skipped.*)$', output, flags=re.MULTILINE)
    summary = re.findall(r'^Ran (\d+) tests? in [0-9.]+s$', output, flags=re.MULTILINE)
    lines = output.rstrip().splitlines()
    if not lines:
        return None
    if (not truncated and summary == ['1'] and rows == ['ok'] and lines[-1] == 'OK'
            and command['exit_code'] == 0):
        return 'pass'
    # Native adapters cap ordinary terminal output at 512 characters. A
    # diagnostic failure may retain the named assertion but omit the footer.
    failure_footer = ((summary == ['1'] and lines[-1] == 'FAILED (failures=1)')
                      or (truncated and not summary))
    if (rows == ['FAIL'] and failure_footer and command['exit_code'] == 1
            and re.search(rf'^FAIL: {description}$', output, flags=re.MULTILINE)
            and re.search(r'^AssertionError(?:$|:)', output, flags=re.MULTILINE)):
        return 'fail'
    return None


def _nanoseconds(value):
    # Codex passes nanoseconds and OpenCode passes milliseconds since Unix epoch.
    # Hermes' history indices establish order only, not a file's mutation time.
    if 10**17 <= value < 10**19:
        return value
    if 10**11 <= value < 10**13:
        return value * 10**6
    return None


def _outcome_events(events, snapshot, root, changed_at):
    if not isinstance(events, (list, tuple)) or len(events) > 64:
        return None
    commands = _ordered_commands(events)
    if not commands:
        return None
    test_id = snapshot['test_id']
    outcomes = []
    for _, event, command, parts in commands:
        # Refuse a contradictory or ambiguous unittest command in the same turn.
        if not any(re.search(r'\bunittest\b', part) for part in parts):
            continue
        python = _unittest(command['command'], test_id)
        result = _test_result(test_id, command)
        if not python or not result or command.get('cwd') != str(root):
            return None
        tool = event['tool'].lower()
        if (command.get('cwd_explicit', tool not in {'bash', 'shell'}) is not True
                or (result == 'pass' and not _successful_scoped_command(event, command, str(root)))
                or (result == 'fail' and event['status'] != 'error')):
            return None
        start, end = (_nanoseconds(command[key]) for key in ('start', 'end'))
        if not start or not end:
            return None
        outcomes.append((result, python, start, end, event['id']))
    if [row[0] for row in outcomes] != ['fail', 'pass']:
        return None
    failed, passed = outcomes
    if (failed[1] != passed[1] or not snapshot['started_ns'] <= failed[2] < failed[3]
            < changed_at < passed[2] < passed[3] <= time_ns()):
        return None
    return sha256(passed[4].encode()).hexdigest()


def outcome_events(events, snapshot, root):
    """Return the final native event ID digest for an observed failure then pass."""
    try:
        with _changed_source({'root': root}, snapshot, protect=False) as (changed_at, _):
            return _outcome_events(events, snapshot, root, changed_at)
    except _CAPTURE_ERRORS:
        return None


def diagnostic(config, snapshot, events):
    """Bind the final check event and the observed source hash in one inspection."""
    try:
        with _changed_source(config, snapshot) as (changed_at, digest):
            completed = _outcome_events(events, snapshot, config['root'], changed_at)
            if completed is None:
                return None
            facts = _facts(snapshot, digest)
            facts['checks'].append(
                f'Native unittest reported an assertion failure, then a pass for {snapshot["test_id"]}.')
            return facts, completed
    except _CAPTURE_ERRORS:
        return None
