"""Bounded observations of completed native work, with no tool payload retention."""
from collections import Counter
import json
import math
import posixpath
from pathlib import PurePosixPath
import re
import shlex

MAX_EVENTS = 128
MAX_ACTIONS = 24
_DIGEST = re.compile(r'[a-f0-9]{64}\Z')
_SKILL = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*\Z')
_REVIEW_COUNTS = ('tool_iterations_since_skill_review', 'skill_nudge_interval')
_REVIEW_FLAGS = ('skill_review_due', 'background_review_enabled')
_STATUS = {'ok', 'error', 'unknown', 'timeout', 'denied', 'unavailable'}
_REMOTE = {
    'get_page': ('wiki', 'read'), 'get_page_content': ('wiki', 'read'),
    'update_page': ('wiki', 'change'), 'patch_page': ('wiki', 'change'),
    'get_issue': ('issue', 'read'), 'update_issue': ('issue', 'change'),
    'get_file_contents': ('git', 'read'), 'get_pull_request': ('git', 'read'),
    'get_check_runs': ('git', 'check'), 'get_pull_request_status': ('git', 'check'),
    'list_workflow_runs': ('git', 'check'), 'get_workflow_run': ('git', 'check'),
    'replace_slide_text': ('slides', 'change'), 'get_presentation': ('slides', 'read'),
    'get_slide': ('slides', 'read'), 'render_slide': ('slides', 'check'),
    'get_page_thumbnail': ('slides', 'check'),
    'query': ('data', 'read'), 'get_graph': ('data', 'read'),
}
_LOCAL = {
    'read': 'read', 'read_file': 'read', 'write': 'change', 'write_file': 'change',
    'edit': 'change', 'patch': 'change', 'apply_patch': 'change', 'file_change': 'change',
}


def real_call(event):
    receipt = event.get('task_file')
    return (event.get('completed') is True and event.get('countable') is not False
            and event.get('status') not in ('denied', 'unavailable')
            and not (isinstance(receipt, dict) and receipt.get('not_run') is True))


def _command(raw):
    if not isinstance(raw, dict):
        return None
    command = raw.get('command')
    if isinstance(command, str) and len(command) <= 8192:
        try:
            argv = shlex.split(command)
        except ValueError:
            return None
    elif (isinstance(command, list) and len(command) <= 128
          and all(isinstance(part, str) and len(part) <= 8192 for part in command)):
        argv = command
    else:
        return None
    if len(argv) == 3 and PurePosixPath(argv[0]).name in ('sh', 'bash', 'zsh') and argv[1] in ('-c', '-lc'):
        try:
            argv = shlex.split(argv[2])
        except ValueError:
            return None
    if not argv or any(set(part) & set(';&|<>`\n\r$') for part in argv):
        return None
    program = PurePosixPath(argv[0]).name
    for runner in ('pytest', 'unittest'):
        if program == runner or (program in ('python', 'python3') and argv[1:3] == ['-m', runner]):
            return ({'area': 'tests', 'operation': 'check', 'check': runner}, None)
    if program == 'git' and argv[1:2] in (['diff'], ['status']):
        return ({'area': 'git', 'operation': 'read'}, None)
    if program in ('jq', 'yq'):
        return ({'area': 'data', 'operation': 'compute'}, None)
    if program == 'cat' and len(argv) == 2 and not argv[1].startswith('-'):
        cwd = raw.get('cwd')
        target = (posixpath.normpath(posixpath.join(cwd, argv[1]))
                  if isinstance(cwd, str) and cwd.startswith('/') else None)
        return ({'area': 'file', 'operation': 'read'}, _target([target]))
    return None


def _target(parts):
    if (isinstance(parts, list) and 0 < len(parts) <= 4
            and all(isinstance(p, str) and 0 < len(p) <= 512 and '\0' not in p for p in parts)):
        return tuple(parts)
    return None


def _action(event, status):
    tool = event.get('tool', '').lower()
    native = event.get('native_command') or event.get('task_command') or event.get('command_sample')
    if recognized := _command(native):
        action, target = recognized
        exit_code = native.get('exit_code')
        if type(exit_code) is int and -255 <= exit_code <= 255:
            action['exit_code'] = exit_code
    elif tool in _LOCAL:
        action = {'area': 'file', 'operation': _LOCAL[tool]}
        local_receipt = event.get('task_file')
        target = (_target([local_receipt.get('path')]) if isinstance(local_receipt, dict) else None)
        target = target or _target(event.get('target'))
    else:
        operation = event.get('native_operation', tool.rpartition('__')[2])
        remote = _REMOTE.get(operation) if tool.startswith('mcp') and isinstance(operation, str) else None
        if remote:
            area, operation = remote
            action = {'area': area, 'operation': operation}
            target = _target(event.get('target'))
        else:
            action, target = {'area': 'tool', 'operation': 'call'}, None
            if isinstance(native, dict) and type(native.get('exit_code')) is int and -255 <= native['exit_code'] <= 255:
                action['exit_code'] = native['exit_code']
    code = action.get('exit_code')
    action['status'] = status if code is None or status not in ('ok', 'unknown') else 'ok' if code == 0 else 'error'
    return action, target


_CONCLUSIONS = {'success', 'failure', 'cancelled', 'skipped', 'neutral', 'timed_out', 'action_required'}
_CHANGE_FIELDS = {'wiki': ('title', 'body', 'content'), 'issue': ('summary', 'status', 'description',
                                                               'priority', 'resolution')}
_UNITS = {'count', 'milliseconds', 'seconds', 'bytes', 'bits/s', 'bytes/s', 'percent', 'ratio'}
_PERIODS = {'minute', 'hour', 'day', 'week', 'month'}


def _reported(event, action):
    area, operation = action['area'], action['operation']
    if area == 'tests':
        command = event.get('command_sample') or event.get('native_command') or event.get('task_command')
        output = command.get('output') if isinstance(command, dict) else None
        if not isinstance(output, str):
            return {}, {}
        if action['check'] == 'pytest':
            line = re.search(r'(?m)^=* *(\d{1,6} \w+(?:, \d{1,6} \w+)*) in \d+(?:\.\d+)?s *=* *$', output[-512:])
            if line:
                counts = {name: int(number) for number, name in re.findall(r'(\d+) (\w+)', line[1])
                          if name in ('passed', 'failed', 'skipped', 'error', 'errors', 'xfailed', 'xpassed')}
                if counts:
                    return {'tests': counts}, {}
        else:
            line = re.search(r'(?m)^Ran (\d{1,6}) tests? in \d+(?:\.\d+)?s$', output[-512:])
            if line:
                failure = re.search(r'(?m)^FAILED \(([^\n]{1,120})\)$', output[-512:])
                counts = ({key: int(count) for key, count in re.findall(r'(failures|errors|skipped)=(\d{1,6})',
                                                                        failure[1])} if failure else {})
                return {'tests': {'ran': int(line[1]), **counts}}, {}
        return {}, {}
    encoded = event.get('result_sample')
    if not isinstance(encoded, str) or len(encoded) > 8192 or action['status'] != 'ok':
        return {}, {}
    try:
        sample = json.loads(encoded)
    except (ValueError, RecursionError):
        return {}, {}
    if not isinstance(sample, dict):
        return {}, {}
    if area in _CHANGE_FIELDS and operation in ('read', 'change'):
        fields = {}
        for name in _CHANGE_FIELDS[area]:
            value = sample.get(name)
            if isinstance(value, dict):
                value = value.get('key')
            if isinstance(value, str) and 0 < len(value) <= 512:
                fields[name] = value
        return {}, fields
    if area == 'git' and operation == 'check':
        runs = sample.get('check_runs', [sample])
        if isinstance(runs, list) and len(runs) <= 64:
            counts = Counter(run.get('conclusion') for run in runs if isinstance(run, dict)
                             and isinstance(run.get('conclusion'), str) and run['conclusion'] in _CONCLUSIONS)
            if counts:
                return {'ci_conclusions': dict(sorted(counts.items()))}, {}
    if area == 'slides':
        if operation == 'read' and isinstance(elements := sample.get('pageElements'), list) and len(elements) <= 1000:
            return {'slide_elements': len(elements)}, {}
        width, height = sample.get('width'), sample.get('height')
        if operation == 'check' and all(type(n) is int and 0 < n <= 20000 for n in (width, height)):
            return {'render_dimensions_px': [width, height]}, {}
    if area == 'data':
        value, unit, period = sample.get('value'), sample.get('unit'), sample.get('period')
        if (type(value) in (float, int) and -1e15 <= value <= 1e15 and math.isfinite(value)
                and isinstance(unit, str) and unit in _UNITS and isinstance(period, str) and period in _PERIODS):
            return {'measurement': {'value': value, 'unit': unit, 'period': period}}, {}
    return {}, {}


def capture_summary(events, bindings, capture_facts, harness):
    """Discard all free text, raw inputs/outputs, and external target identifiers."""
    summary = {}
    unique, conflicts = {}, set()
    for event in events:
        identity = event['id']
        if unique.setdefault(identity, event) != event:
            conflicts.add(identity)
    changes = {}
    failed_checks = set()
    actions = []
    seen = set()
    for event in events:
        status = event.get('status')
        status = status if isinstance(status, str) and status in _STATUS else 'unknown'
        identity = event['id']
        if identity in seen or identity in conflicts or event.get('native_conflict') is True:
            continue
        seen.add(identity)
        if not real_call({**event, 'status': status}) and status not in ('denied', 'unavailable'):
            continue
        action, target = _action(event, status)
        reported, fields = _reported(event, action)
        if reported:
            action['reported'] = reported
        if harness == 'codex' and action['area'] == 'tests' and real_call(event):
            # Compare only within this turn, before discarding paths and arguments.
            # A rerun is a reason to review the task, never proof of a repair.
            counts = reported.get('tests', {})
            if action['status'] == 'ok' and any(
                    counts.get(key) for key in ('failed', 'failures', 'error', 'errors')):
                action['status'] = 'error'
            command = event.get('native_command') or event.get('task_command') or event['command_sample']
            cwd = command.get('cwd')
            if isinstance(cwd, str) and cwd:
                check = (cwd, json.dumps(command['command']))
                if action['status'] == 'error':
                    failed_checks.add(check)
                elif (action['status'] == 'ok' and check in failed_checks
                      and (counts.get('ran') or counts.get('passed'))):
                    action['reran_failed_check'] = True
        if target:
            key = action['area'], target
            if action['status'] == 'ok' and action['operation'] == 'change':
                changes[key] = fields
            elif action['status'] == 'ok' and action['operation'] == 'read' and key in changes:
                # Completion order alone does not establish a causal check.
                action['read_after_change'] = True
                matched = sorted(name for name, value in fields.items() if changes[key].get(name) == value)
                if matched:
                    action['matching_returned_fields'] = matched
            elif action['operation'] == 'change':
                changes.pop(key, None)
        if action['operation'] != 'call' or action['status'] not in ('ok', 'unknown'):
            actions.append(action)
    if actions:
        summary['actions'] = actions[-MAX_ACTIONS:]
    if not isinstance(capture_facts, dict):
        return summary
    names = capture_facts.get('available')
    if isinstance(names, list):
        summary['available'] = sorted({name for name in names[:128]
                                       if isinstance(name, str) and len(name) <= 64 and _SKILL.fullmatch(name)})
    if harness == 'hermes':
        for field in ('native_loaded', 'reused_after_patch'):
            names = capture_facts.get(field)
            if isinstance(names, list):
                known = set(bindings)
                if field == 'native_loaded':
                    known.update(summary.get('available', ()))
                summary[field] = sorted({name for name in names[:128] if isinstance(name, str) and name in known})
        signals = capture_facts.get('review_signals')
        if isinstance(signals, dict):
            summary['review_signals'] = {
                **{name: signals[name] for name in _REVIEW_COUNTS if type(signals.get(name)) is int
                   and 0 <= signals[name] <= 2**31 - 1},
                **{name: signals[name] for name in _REVIEW_FLAGS if type(signals.get(name)) is bool},
            }
    return summary


def turn_facts(db, harness, session, turn, *, config=None):
    """Read observations for one turn without converting activity into proof of success."""
    key = (harness, session, turn)
    meta = {}
    sources = set()
    tool_calls = 0
    for row in db.execute("SELECT details, kind FROM observations WHERE harness=? AND session=? AND turn=? "
                          "AND kind IN ('turn_facts','tool') ORDER BY id LIMIT ?", (*key, MAX_EVENTS + 1)):
        detail = json.loads(row['details'])
        if source := detail.get('hermes_profile'):
            sources.add(source)
        if row['kind'] == 'turn_facts':
            meta = detail
        elif not detail.get('history_import') and real_call(detail):
            tool_calls += 1
    if len(sources) > 1:
        # A rare native identity collision across profiles is ambiguous.
        meta, tool_calls = {}, 0
    message = db.execute("SELECT bindings FROM messages WHERE harness=? AND session=? AND turn=? AND role='assistant'",
                         key).fetchone()
    loaded = {name: digest for name, digest in json.loads(message['bindings'] if message else '{}').items()
              if isinstance(digest, str) and _DIGEST.fullmatch(digest)}
    skills = {'loaded': loaded}
    for field in ('available', 'native_loaded', 'reused_after_patch'):
        if meta.get(field):
            allowed = config.get('skills', {}) if field == 'available' and config is not None else None
            skills[field] = [name for name in meta[field] if allowed is None or name in allowed]
    if len(loaded) == 1:
        skill, version = next(iter(loaded.items()))
        feedback = db.execute("SELECT DISTINCT kind FROM observations WHERE harness=? AND session=? AND turn=? "
                              "AND skill=? AND version=? AND kind IN ('correction','failure') AND json_valid(details) "
                              "AND json_extract(details,'$.review_turn')<>turn ORDER BY kind", (*key, skill, version))
        gaps = [{'skill': skill, 'version': version, 'kind': row[0]} for row in feedback]
        if gaps:
            skills['gaps'] = gaps
    return {'tool_calls': tool_calls, 'actions': meta.get('actions', []), 'skills': skills,
            'review_signals': meta.get('review_signals', {})}
