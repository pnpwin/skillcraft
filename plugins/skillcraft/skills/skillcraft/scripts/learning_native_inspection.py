"""Recognize artifact inspection receipts from bounded native tool events."""

import json
from pathlib import PurePosixPath
import re
import shlex


MAX_COMMAND = 8192
MAX_RECEIPT = 8192
LEGACY_OUTPUT_CAP = 512
TERMINALS = {'command', 'exec', 'bash', 'shell', 'terminal'}
SHELLS = {'sh', 'bash', 'zsh', '/bin/sh', '/bin/bash', '/bin/zsh'}
SHELL_FLAGS = {'-c', '-lc'}
PYTHON = re.compile(r'python(?:3(?:\.[0-9]+)?)?')
SHA256 = re.compile(r'[a-f0-9]{64}')
IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}')
SHELL_WORD = r"(?:[\w/.:@%+,=-]+|'[\w/.:@%+,= -]+'|\"[\w/.:@%+,= -]+\")"
SHELL_LINE = re.compile(rf'[ \t]*{SHELL_WORD}(?:[ \t]+{SHELL_WORD})*[ \t]*')
JQ_PATH = r'[\w./][\w./-]*'
JQ_FILE = rf"""(?:{JQ_PATH}|'{JQ_PATH}'|"{JQ_PATH}")"""
# Match the original shell spelling. Tokenization alone loses the difference
# between a redirection and a quoted '<' or '>' argument.
JQ_STDIN_WRITE = re.compile(
    r"[ \t]*(?:jq|/usr/bin/jq|/opt/homebrew/bin/jq)[ \t]+"
    r"(?:(?:-c|-e|-ce|-ec|--compact-output|--exit-status)[ \t]+)?"
    r"""(?:'[^'\r\n]+'|"[^"\r\n]+"|\.[\w.]*)[ \t]*"""
    rf"<[ \t]*{JQ_FILE}[ \t]*>[ \t]*{JQ_FILE}[ \t]*"
)
JQ_REPORT_READ = re.compile(
    rf"[ \t]*(?:jq|/usr/bin/jq|/opt/homebrew/bin/jq)[ \t]+(?:-e|--exit-status)[ \t]+"
    rf"(?:--slurpfile[ \t]+[A-Za-z_][A-Za-z0-9_]*[ \t]+(?P<fixture>{JQ_PATH})[ \t]+)?"
    rf"'[^'\r\n]+'[ \t]+(?P<report>{JQ_PATH})[ \t]*"
)
DIGESTS = ('config_sha256', 'dataset_sha256', 'input_hash', 'output_state_sha256')
RECEIPT_KEYS = {'inspected', 'phase', 'topic', 'case_id', 'passed', *DIGESTS}


def _absolute(value):
    if not isinstance(value, str) or not value.startswith('/') or value.startswith('//'):
        return False
    return str(PurePosixPath(value)) == value and '..' not in PurePosixPath(value).parts


def _shell_words(command):
    if not isinstance(command, str) or len(command) > MAX_COMMAND or not SHELL_LINE.fullmatch(command):
        return None
    return shlex.split(command)


def _command_parts(command):
    if isinstance(command, str) and command.strip() and len(command) <= MAX_COMMAND:
        return [command]
    if (isinstance(command, list) and command and all(isinstance(part, str) for part in command)
            and command[0] and sum(map(len, command)) <= MAX_COMMAND):
        return command
    return None


def _invocation(command, root, launcher, interpreter):
    if isinstance(command, list):
        if len(command) == 3 and command[0] in SHELLS and command[1] in SHELL_FLAGS:
            argv = _shell_words(command[2])
        else:
            argv = command
    else:
        argv = _shell_words(command)
    if not argv or len(argv) != 12:
        return None
    python, isolate, no_bytecode, script, action, scope, topic_flag, topic, case_flag, case, inspect, phase = argv
    if (python != interpreter
            or (isolate, no_bytecode, script, action, scope) != ('-I', '-B', launcher, 'verify-artifact', root)
            or (topic_flag, case_flag, inspect) != ('--topic', '--case', '--inspect')
            or phase not in {'before', 'after'} or not IDENTIFIER.fullmatch(topic)
            or not IDENTIFIER.fullmatch(case)):
        return None
    return topic, case, phase


def _unique_object(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('Duplicate inspection receipt field')
    return fields


def _receipt(command, topic, case, phase):
    output = command.get('output')
    if not isinstance(output, str) or not 0 < len(output) <= MAX_RECEIPT:
        return None
    # Old adapters only retain the first 512 characters. At that boundary the
    # complete JSON object could be followed by dropped text or a second object.
    if command.get('output_truncated', len(output) >= LEGACY_OUTPUT_CAP) is not False:
        return None
    try:
        value = json.loads(output, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(value, dict) or set(value) != RECEIPT_KEYS
            or value['inspected'] is not True or value['phase'] != phase
            or value['topic'] != topic or value['case_id'] != case
            or any(not isinstance(value[key], str) or not SHA256.fullmatch(value[key]) for key in DIGESTS)
            or (phase == 'before' and value['passed'] is not None)
            or (phase == 'after' and type(value['passed']) is not bool)):
        return None
    return value


def _stable_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable()
            and not any(char.isspace() for char in value) and value != 'unknown'
            and not value.startswith('unknown:'))


def _probe(event, command, invocation, root):
    topic, case, phase = invocation
    tool = event['tool'].lower()
    status = event.get('status')
    # Codex records the actual cwd in CommandExecution. Hermes requires an
    # explicit workdir. OpenCode otherwise falls back to the project directory.
    if (command.get('cwd') != root
            or command.get('cwd_explicit', tool not in {'bash', 'shell'}) is not True
            or type(command.get('exit_code')) is not int or command['exit_code'] != 0
            or not isinstance(status, str)
            or status not in ({'ok', 'unknown'} if tool == 'command' else {'ok'})):
        return None
    return _receipt(command, topic, case, phase)


def _written_artifact(command):
    from scripts.learning_tool_recovery import _artifact_name, _command_target

    try:
        if target := _command_target(command):
            return target[1]
    except (ValueError, TypeError, SyntaxError, UnicodeError, RecursionError):
        return None
    if isinstance(command, list):
        argv = (_shell_words(command[2]) if len(command) == 3 and command[0] in SHELLS
                and command[1] in SHELL_FLAGS else command)
    else:
        argv = _shell_words(command)
    if argv and len(argv) == 3 and argv[0] in {'cp', '/bin/cp', '/usr/bin/cp'} and not argv[1].startswith('-'):
        return _artifact_name(argv[2])
    return None


def _ordered_commands(events):
    if not isinstance(events, (list, tuple)):
        return None
    ids = set()
    commands = []
    previous_end = None
    for index, event in enumerate(events):
        if not isinstance(event, dict) or not _stable_id(identity := event.get('id')) or identity in ids:
            return None
        ids.add(identity)
        tool = event.get('tool')
        status = event.get('status')
        if (not isinstance(tool, str) or not isinstance(status, str)
                or event.get('completed') is not True or event.get('native_conflict')):
            return None
        command = event.get('native_command')
        if tool.lower() not in TERMINALS:
            if command is not None or status not in {'ok', 'error'}:
                return None
            continue
        if not isinstance(command, dict):
            return None  # A terminal with unknown command or order may be another inspection.
        start, end = command.get('start'), command.get('end')
        if (type(start) is not int or type(end) is not int or not 0 <= start < end <= 2**63 - 1
                or previous_end is not None and start < previous_end):
            return None
        previous_end = end
        raw = command.get('command')
        parts = _command_parts(raw)
        if (parts is None or type(command.get('exit_code')) is not int
                or not isinstance(command.get('output'), str)):
            return None
        commands.append((index, event, command, parts))
    return commands


def _successful_scoped_command(event, command, root):
    tool = event['tool'].lower()
    return (command.get('cwd') == root and command.get('cwd_explicit', tool not in {'bash', 'shell'}) is True
            and command['exit_code'] == 0
            and event['status'] in ({'ok', 'unknown'} if tool == 'command' else {'ok'}))


def _literal_path(path, root):
    if not re.fullmatch(r'[\w./-]+', path):
        return None
    if path.startswith('/'):
        prefix = root + '/'
        if not path.startswith(prefix):
            return None
        path = path[len(prefix):]
    return path if all(part not in ('', '.', '..') for part in path.split('/')) else None


def _inner_command(raw):
    if isinstance(raw, list) and len(raw) == 3 and raw[0] in SHELLS and raw[1] in SHELL_FLAGS:
        return raw[2]
    return raw


def _report_command(raw, root, *, project_relative=False):
    from scripts.learning_tool_recovery import _artifact_name, _command_target

    raw = _inner_command(raw)
    if isinstance(raw, str):
        if any(char in raw for char in '#$`\\\r\n'):
            return None
        try:
            lexer = shlex.shlex(raw, posix=True, punctuation_chars='<>;&|')
            lexer.whitespace_split = True
            lexer.commenters = ''
            argv = list(lexer)
        except ValueError:
            return None
    else:
        argv = raw
    if not argv:
        return None
    program = argv[0]
    # Compact output changes whitespace only. Keep the original command for
    # shell validation and limit this form to independently rechecked JSON.
    if (project_relative and isinstance(raw, str) and len(argv) == 6
            and argv[1] in ('-c', '--compact-output')):
        argv = [program, *argv[2:]]
    copy = len(argv) == 3 and program in {'cp', '/bin/cp', '/usr/bin/cp'} and not argv[1].startswith('-')
    if copy:
        source, target = argv[1:]
    elif project_relative and isinstance(raw, str) and JQ_STDIN_WRITE.fullmatch(raw):
        # Only ordinary tasks independently recompute the expected JSON.
        program_filter, _, source, _, target = argv[-5:]
        if program_filter.startswith('-'):
            return None
    elif (isinstance(raw, str) and len(argv) == 5 and not argv[1].startswith('-')
          and not argv[2].startswith('-') and argv[3] == '>'
          and (native := _command_target(raw)) and native[0] == 'jq'):
        source, target = argv[2], argv[4]
    else:
        return None
    source, target = _literal_path(source, root), _literal_path(target, root)
    if source and target and project_relative:
        return target, source, copy
    if source and target and (output := _artifact_name(target)):
        return output, source, copy
    return None


def _report_read(raw, root):
    raw = _inner_command(raw)
    if isinstance(raw, str) and (check := JQ_REPORT_READ.fullmatch(raw)):
        # The single-quoted jq program writes to stdout. Only preserve the
        # earlier writer; its recorded input and our own check still decide the proof.
        fixture = check['fixture']
        return bool(_literal_path(check['report'], root) and (fixture is None or _literal_path(fixture, root)))
    argv = _shell_words(raw) if isinstance(raw, str) else raw
    if not argv:
        return False
    program = PurePosixPath(argv[0]).name
    return (program in {'cat', 'head', 'ls', 'wc'}
            and argv[0] in {program, f'/bin/{program}', f'/usr/bin/{program}'}
            and all(_literal_path(arg, root) for arg in argv[1:]))


def report_writes(events, root):
    """Map report paths to native writes that name a single local input."""
    root = str(root)
    if not _absolute(root) or not (commands := _ordered_commands(events)):
        return None
    written = {}
    commands_by_index = {index: (command, parts) for index, _, command, parts in commands}
    for index, event in enumerate(events):
        terminal = commands_by_index.get(index)
        if terminal is None:
            if event['tool'].lower() not in {'read', 'read_file'}:
                written.clear()
            continue
        command, parts = terminal
        raw = command['command']
        if any('verify-artifact' in part for part in parts):
            return None
        if _successful_scoped_command(event, command, root) and (write := _report_command(raw, root)):
            output, source, copy = write
            written[output] = (event['id'], source, copy)
        elif not _report_read(raw, root):
            written.clear()
    return written


def inspection_pair(events, root, launcher, *, interpreter):
    """Return the unique ordered receipt pair, or None for incomplete evidence."""
    root, launcher, interpreter = str(root), str(launcher), str(interpreter)
    if (not all(map(_absolute, (root, launcher, interpreter)))
            or not PYTHON.fullmatch(PurePosixPath(interpreter).name)
            or not (commands := _ordered_commands(events))):
        return None
    probes = []
    middle_intervals = []
    commands_by_index = {index: (command, parts) for index, _, command, parts in commands}
    for index, event in enumerate(events):
        terminal = commands_by_index.get(index)
        if terminal is None:
            if event['tool'].lower() not in {'read', 'read_file'}:
                middle_intervals.clear()
            continue
        command, parts = terminal
        raw = command['command']
        start, end = command['start'], command['end']
        if invocation := _invocation(raw, root, launcher, interpreter):
            receipt = _probe(event, command, invocation, root)
            if receipt is None or invocation[-1] != ('before' if not probes else 'after'):
                return None
            if invocation[-1] == 'after' and index != len(events) - 1:
                return None
            probes.append((event['id'], start, end, receipt))
        elif any('verify-artifact' in part for part in parts):
            return None  # Unsupported inspection spelling or composition leaves the pair ambiguous.
        elif probes and _successful_scoped_command(event, command, root) and (output := _written_artifact(raw)):
            middle_intervals.append((start, end, output))
        elif not _report_read(raw, root):
            middle_intervals.clear()

    if len(probes) != 2:
        return None
    before_id, _, before_end, before = probes[0]
    after_id, after_start, _, after = probes[1]
    writes = {output for start, end, output in middle_intervals if before_end < start < end < after_start}
    if (not writes
            or any(before[key] != after[key] for key in ('topic', 'case_id', *DIGESTS[:-1]))
            or before['output_state_sha256'] == after['output_state_sha256']):
        return None
    return {'before': before, 'after': after, 'event_ids': [before_id, after_id], 'written_artifacts': writes}
