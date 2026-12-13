"""Bind a native format check to a project skill. Never execute the reported command."""

from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
from time import time_ns

from scripts import learning_task_files as files
from scripts.learning_native_inspection import (
    PYTHON, _inner_command, _ordered_commands, _shell_words, _successful_scoped_command, _unique_object,
)
from scripts.learning_task_tests import _nanoseconds

OPERATION = 'skill-metadata'
REQUIREMENT = 'Check the format of a project skill against its directory and SKILL.md metadata.'
_SUBJECT = re.compile(r'\b(?:skills?\b|skill\.md\b|skillcraft\b|скилл?\w*|навык\w*|quick_validate\b)', re.I)


def watch(config, prompt):
    # No output is claimed or reserved. Learn only the property of the file
    # actually inspected during this turn, even if the answer was truncated.
    if not isinstance(prompt, str) or not _SUBJECT.search(prompt):
        return None
    with files._project(Path(config['root'])) as (_, identity):
        return {'operation': OPERATION, 'root_id': identity, 'started_ns': time_ns(),
                'requirement': REQUIREMENT}


def _target(command, root):
    raw = _inner_command(command['command'])
    args = _shell_words(raw) if isinstance(raw, str) else raw
    if not args:
        return None
    if args[0] == 'rtk':
        args = args[1:]
    if not args or not PYTHON.fullmatch(PurePosixPath(args[0]).name):
        return None
    args = args[1:]
    if args[:1] == ['-B']:
        args = args[1:]
    if (len(args) < 2 or PurePosixPath(args[0]).name != 'quick_validate.py'
            or args[2:] not in ([], ['--lint'], ['--json'], ['--lint', '--json'], ['--json', '--lint'])):
        return None
    cwd = PurePosixPath(command['cwd'])
    if not cwd.is_relative_to(root) or '..' in cwd.parts or not args[1] or args[1].startswith('-'):
        return None
    directory = (cwd / args[1]).relative_to(root)
    if not _allowed(directory):
        return None
    return directory, '--lint' in args, '--json' in args, cwd / args[0]


def _validator(config, command, root, start):
    """Filter the event by entrypoint. Only _inspect establishes the file property.

    Neither a Python executable name nor a checkout establishes which code a
    process loaded. No process attestation is stored or exposed to Reflect.
    """
    from scripts import quick_validate

    trusted = Path(quick_validate.__file__)
    if command == trusted:
        return trusted.stat().st_ctime_ns <= start
    path = command.relative_to(root)
    if (len(path.parts) > 16 or '..' in path.parts
            or not all(re.fullmatch(r'[\w-][\w.-]{0,80}', part) for part in path.parts)):
        return False
    with files._project(Path(root)) as (fd, _):
        data, state = files._read(fd, path)
        files._check_holdout(config, fd, (path, data, None))
        return state[-1] <= start and data == trusted.read_bytes()


def _allowed(directory):
    parts = directory.parts
    return (1 <= len(parts) <= 10 and (parts[0] != '.agents' or parts[:2] == ('.agents', 'skills'))
            and all(re.fullmatch(r'[\w-][\w.-]{0,80}', p) or (i == 0 and p == '.agents')
                    for i, p in enumerate(parts)))


def _inspect(config, snapshot):
    from scripts.quick_validate import REVISION, recommendations, validate_metadata
    from scripts.utils import parse_frontmatter

    path = PurePosixPath(snapshot['input_path'])
    directory = path.parent
    if (not _allowed(directory) or path.name != 'SKILL.md' or set(directory.parts) & set(config.get('excluded_skills', ()))
            or snapshot['requirement'] != REQUIREMENT or type(snapshot['lint']) is not bool):
        raise ValueError('Not an eligible project skill')
    with files._project(Path(config['root'])) as (fd, identity):
        if identity != snapshot['root_id']:
            raise ValueError('Changed project')
        raw, state = files._read(fd, path)
        files._check_holdout(config, fd, (path, raw, None))
        text = raw.decode('utf-8')
        meta, body = parse_frontmatter(text, required=True)
        if (not body.strip() or validate_metadata(meta, directory.name, allow_short_description=snapshot['lint'])
                or files._state(fd, path) != state):
            raise ValueError('Unconfirmed skill metadata')
        digest = sha256(raw).hexdigest()
        # Copying a skill, renaming its folder or rewriting its header is not a new procedure.
        content = ' '.join(body.casefold().split())
        normalized = ' '.join(re.sub(r'(?<![\w-])' + re.escape(directory.name.casefold()) + r'(?![\w-])',
                                     ' ', content).split())
        if not normalized:
            raise ValueError('No procedure')
        family = sha256((OPERATION + REVISION + str(snapshot['lint'])).encode()).hexdigest()
        facts = {'input': sha256(content.encode()).hexdigest(), 'output': digest, 'family': family,
                 'normalized_body': sha256(normalized.encode()).hexdigest(),
                 'topic': f'skill-format-{family[:12]}',
                 'checks': ['SKILL.md has a nonempty description and a lowercase name matching the skill directory.',
                            'The check covers metadata only. It establishes no runtime behavior or script result.']}
        warnings = recommendations(meta, text, body)
        return facts, state, warnings


def verify(config, snapshot):
    """Rebuild the same limited result at planning, review and publication."""
    facts, state, _ = _inspect(config, snapshot)
    if state != snapshot['signature']:
        raise ValueError('Skill changed since validation')
    return facts


def _matches(output, digest, warnings, lint, structured):
    from scripts.quick_validate import REVISION

    if structured:
        check = 'skillcraft_lint' if lint else 'agent_skills'
        response = json.loads(output, object_pairs_hook=_unique_object)
        if not isinstance(response, dict) or type(response.get('schema_version')) is not int:
            return False
        return response == dict(schema_version=1, check=check, contract_revision=REVISION, status='PASS',
                                issues=[], recommendations=warnings, skill_md_sha256=digest,
                                evidence=[dict(file='SKILL.md', sha256=digest)])
    lines = ['SkillCraft lint: PASS' if lint else 'Agent Skills: PASS']
    if lint:
        lines.extend('Recommendation: ' + msg for msg in warnings)
    return output.splitlines() == lines


def observe(config, snapshot, events):
    commands = _ordered_commands(events)
    if not commands:
        return None
    found = None
    for _, event, command, parts in commands:
        if any('verify-artifact' in p for p in parts):
            return None
        if not any('quick_validate.py' in p for p in parts):
            continue
        target = _target(command, config['root'])
        output = command['output']
        if (found or not target or not _successful_scoped_command(event, command, command['cwd'])
                or not 0 < len(output) <= 8192 or command.get('output_truncated', len(output) >= 512) is not False):
            return None
        directory, lint, structured, validator = target
        start, end = (_nanoseconds(command[key]) for key in ('start', 'end'))
        if (not start or not end or not snapshot['started_ns'] <= start < end <= time_ns()
                or not _validator(config, validator, config['root'], start)):
            return None
        snapshot.update(input_path=str(directory / 'SKILL.md'), lint=lint)
        facts, state, warnings = _inspect(config, snapshot)
        if state[-1] > start or not _matches(output, facts['output'], warnings, lint, structured):
            return None
        snapshot['signature'] = state
        found = facts, sha256(event['id'].encode()).hexdigest()
    return found
