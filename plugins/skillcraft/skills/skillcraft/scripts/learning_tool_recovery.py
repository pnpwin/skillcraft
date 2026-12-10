"""Bound command evidence for a tool recovery in a checked artifact turn."""
import ast
from hashlib import sha256
from pathlib import Path, PurePosixPath
import re
import shlex


MAX_COMMAND = 8192
MAX_DIAGNOSTIC = 512
PROGRAMS = {'python3', 'python', 'jq', 'ruby', 'perl', 'node'}
SHELLS = {'bash', 'sh', 'zsh', '/bin/bash', '/bin/sh', '/bin/zsh'}
SHELL_FLAGS = {'-c', '-lc'}
SHELL_INPUT = re.compile(r"([^\r\n]+?)\s*<<\s*'([a-zA-Z_]\w{0,31})'\r?\n(.*?)\r?\n\2\s*", re.S)
TOOLCHAIN_DIAGNOSTIC = 'xcode-select: error: No developer tools were found'


def _artifact_name(value):
    if (not isinstance(value, str) or not value.startswith('outputs/')
            or len(value) > 1024 or any(char in value for char in '\x00\n\r\\$~`')
            or any(part in ('', '.', '..') for part in value.split('/'))):
        return None
    path = PurePosixPath(value)
    return path.relative_to('outputs').as_posix() if path.suffix == '.json' else None


def _program(value):
    program = PurePosixPath(value).name
    if program in PROGRAMS and value in {program, f'/usr/bin/{program}', f'/opt/homebrew/bin/{program}'}:
        return program
    return None


def _path_constructor(node):
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'Path'
            and len(node.args) == 1 and not node.keywords and isinstance(node.args[0], ast.Constant)):
        return _artifact_name(node.args[0].value)
    return None


def _copy_input(node):
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in {'read_text', 'read_bytes'} and not node.args and not node.keywords):
        source = node.func.value
        return (isinstance(source, ast.Call) and isinstance(source.func, ast.Name) and source.func.id == 'Path'
                and len(source.args) == 1 and not source.keywords and isinstance(source.args[0], ast.Constant)
                and isinstance(source.args[0].value, str))
    return False


def _python_output(code):
    """Recognize a literal pathlib write without interpreting or running the script."""
    body = ast.parse(code).body
    if len(body) != 2 or not isinstance(body[0], ast.ImportFrom) or not isinstance(body[1], ast.Expr):
        return None
    module = body[0]
    call = body[1].value
    if (module.module != 'pathlib' or module.level != 0
            or [(item.name, item.asname) for item in module.names] != [('Path', None)]
            or not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute)
            or call.func.attr not in {'write_text', 'write_bytes'} or len(call.args) != 1 or call.keywords):
        return None
    value = call.args[0]
    if not ((isinstance(value, ast.Constant) and isinstance(value.value, (str, bytes))) or _copy_input(value)):
        return None
    return _path_constructor(call.func.value)


def _shell_words(text):
    lexer = shlex.shlex(text, posix=False, punctuation_chars='<>;&|\n')
    lexer.whitespace = ' \t\r'
    lexer.whitespace_split = True
    lexer.commenters = ''
    return list(lexer)


def _python_command(argv):
    if (len(argv) == 3 and argv[0] in {'python3', 'python', '/usr/bin/python3'}
            and argv[1] == '-c' and (output := _python_output(argv[2]))):
        return _program(argv[0]), output
    return None


def _command_target(command):
    if isinstance(command, list):
        if (not command or not all(isinstance(part, str) for part in command)
                or sum(map(len, command)) > MAX_COMMAND):
            return None
        if len(command) != 3 or command[0] not in SHELLS or command[1] not in SHELL_FLAGS:
            return _python_command(command)
        command = command[2]
    if not isinstance(command, str) or not command or len(command) > MAX_COMMAND:
        return None
    if heredoc := SHELL_INPUT.fullmatch(command.strip()):
        argv = shlex.split(heredoc[1])
        if argv in [['python3', '-'], ['python', '-'], ['/usr/bin/python3', '-']]:
            if output := _python_output(heredoc[3]):
                return _program(argv[0]), output
        return None
    if any(char in command for char in '#$`\\\r\n'):
        return None
    if command.startswith(('/bin/zsh ', '/bin/bash ', '/bin/sh ')):
        nested = shlex.split(command)
        if len(nested) == 3 and nested[0] in SHELLS and nested[1] in SHELL_FLAGS:
            return _command_target(nested[2])
    if command.startswith(('python3 -c ', 'python -c ', '/usr/bin/python3 -c ')):
        return _python_command(shlex.split(command))
    tokens = _shell_words(command.strip())
    if not tokens or not (program := _program(tokens[0])) or program.startswith('python') or '>' not in tokens:
        return None
    position = tokens.index('>')
    if (position < 2 or len(tokens) != position + 2 or tokens[position - 1].isdigit()
            or any(re.fullmatch(r'[<>;&|\n]+', token) for token in tokens[1:position])):
        return None
    operand = tokens[position + 1]
    if operand[:1] == operand[-1:] and operand[:1] in {'"', "'"}:
        operand = operand[1:-1]
    elif not re.fullmatch(r'[a-zA-Z0-9._/-]+', operand):
        return None
    if output := _artifact_name(operand):
        return program, output
    return None


def command_observation(raw, root):
    """Reduce native shell data to bounded evidence without writing argv or output."""
    if not isinstance(raw, dict):
        return None
    start, end, exit_code = (raw.get(name) for name in ('start', 'end', 'exit_code'))
    cwd, output = raw.get('cwd'), raw.get('output')
    if (any(type(value) is not int for value in (start, end, exit_code))
            or not 0 <= start < end <= 2**63 - 1
            or not isinstance(cwd, str) or not isinstance(output, str)):
        return None
    try:
        if not Path(cwd).is_absolute() or Path(cwd).resolve() != Path(root).resolve():
            return None
        target = _command_target(raw.get('command'))
    except (OSError, RecursionError, RuntimeError, SyntaxError, UnicodeError, ValueError):
        return None
    if not target:
        return None
    program, path = target
    if exit_code == 0:
        outcome = 'completed'
    elif program in {'python3', 'python'} and any(line.startswith(TOOLCHAIN_DIAGNOSTIC)
                                                 for line in output[:MAX_DIAGNOSTIC].splitlines()):
        outcome = 'reported_missing_developer_tools'
    else:
        return None
    return {'program': program, 'artifact': sha256(path.encode()).hexdigest(),
            'start': start, 'end': end, 'outcome': outcome}
