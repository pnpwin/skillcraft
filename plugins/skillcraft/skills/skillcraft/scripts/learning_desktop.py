"""Recover an orphan Desktop Stop without re-issuing tool, feedback or publication evidence."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from scripts import learning, learning_home
from scripts.learning_history import _excerpt
from scripts.learning_observations import observation_kind, retained_text, save_task_text


def _policy(project, profile):
    config = learning.config_for(project)
    if (not config or not config.get('automation') or config.get('automation_needs_approval')
            or config['scope'] != 'project' or str(config['root']) != project or 'sessions' not in config['sources']):
        return None
    configured = config['automation'].get('harnesses', {}).get('codex', {}).get('codex_home')
    if config['managed_defaults'] and configured not in (None, str(profile)):
        return None
    # Without the original inventory we cannot rule out a read of an excluded skill.
    home = learning_home.home_configuration(config)
    if any(c and (c.get('excluded_skills') or c.get('excluded_sources') or c.get('selection') != 'all')
           for c in (config, home)):
        return None
    return config


def recover_stop(project, event):
    if (not isinstance(project, str) or not isinstance(event, dict) or event.get('hook_event_name') != 'Stop'
            or event.get('agent_id') or event.get('agent_type') or not os.environ.get('PLUGIN_DATA')
            or os.environ.get(learning.INTERNAL) == '1'):
        return False
    session, turn = event.get('session_id'), event.get('turn_id')
    if not all(isinstance(item, str) and item for item in (session, turn)):
        return False
    profile = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser().resolve()
    config = _policy(project, profile)
    if not config:
        return False
    state_file = Path(os.environ['PLUGIN_DATA']) / 'learning-capture' / (sha256(session.encode()).hexdigest() + '.json')
    try:
        state = json.loads(state_file.read_bytes())
        if (not isinstance(state, dict) or state.get('learning_root') != project or state.get('pending_turn') == turn
                or state.get('last_assistant_turn') == turn or not isinstance(state.get('prompt_turns', []), list)
                or turn in state.get('prompt_turns', [])):
            return False
    except (OSError, ValueError):
        return False
    prompt = _desktop_prompt(event, session, turn, project, profile)
    if not prompt:
        return False
    return _record_pair(config, profile, session, turn, prompt, _visible_answer(event['last_assistant_message']))


def _visible_answer(text):
    # Only a single trailing citation may be missing from the Stop payload.
    start, end = '<oai-mem-citation>', '</oai-mem-citation>'
    if start not in text and end not in text:
        return text
    if text.count(start) == text.count(end) == 1 and text.rstrip().endswith(end):
        return text.split(start)[0]
    return None


def _record_pair(config, profile, session, turn, prompt, answer):
    """Only for verified source pairs. Never change the pending turn, wake a worker or credit a skill."""
    if not all(text and text.strip() for text in (prompt, answer)):
        return False
    extended = learning.retain_task_content(config['automation']) and not observation_kind(prompt, config)
    if not extended and max(len(prompt), len(answer)) > 65536:
        return False
    cleaned = (_excerpt(prompt, limit=None), _excerpt(answer, limit=None))
    user, assistant = map(retained_text, cleaned)
    if not user.strip() or not assistant.strip():
        return False
    key = ('codex', session, turn)
    with learning.connection(config) as db:
        db.execute('BEGIN IMMEDIATE')
        latest = _policy(str(config['root']), profile)
        if not latest or latest['fingerprint'] != config['fingerprint']:
            return False
        if db.execute('SELECT 1 FROM messages WHERE harness=? AND session=? AND turn=?', key).fetchone():
            return False
        for role, excerpt, case in (('user', user, learning.prompt_key(prompt)),
                                    ('assistant', assistant, None)):
            message = db.execute(
                'INSERT INTO messages(harness,session,turn,role,bindings,diagnostic,case_key,excerpt) '
                'VALUES (?,?,?,?,?,?,?,?)',
                (*key, role, '{}', 'Recovered Desktop text only. No skill or tool evidence.', case, excerpt))
            if extended:
                save_task_text(db, message.lastrowid, role, prompt if role == 'user' else answer, excerpt)
        db.execute('INSERT INTO observed_turns(harness,session,turn,prompt,answer) VALUES (?,?,?,?,?)',
                   (*key, user, assistant))
    return True


def _desktop_prompt(event, session, turn, project, profile):
    """Match a live Stop to a single prompt in the latest native Desktop turn."""
    answer = event.get('last_assistant_message')
    if (event.get('stop_hook_active') is not False or event.get('cwd') != project
            or not isinstance(answer, str) or not answer.strip() or not _visible_answer(answer)
            or not all(re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', x) for x in (session, turn))):
        return None
    try:
        path = Path(event['transcript_path'])
        root = profile / 'sessions'
        if root.resolve(strict=True) != root:
            return None
        if (not path.is_absolute() or path.resolve(strict=True) != path or not path.is_relative_to(root)
                or not path.name.startswith('rollout-') or not path.name.endswith(f'-{session}.jsonl')
                or not path.is_file()):
            return None
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o022:
                return None
            first = json.loads(stream.readline(256 * 1024))
            meta = first['payload']
            if (first['type'] != 'session_meta' or meta['id'] != session or meta['cwd'] != project
                    or meta.get('originator') != 'Codex Desktop' or meta.get('source') != 'vscode'
                    or meta.get('thread_source') != 'user' or meta.get('parent_thread_id')):
                return None
            # A clipped start is ambiguous. Do not recover it from adjacent turns.
            window = 8 * 1024 * 1024
            if info.st_size - stream.tell() > window:
                stream.seek(-window, os.SEEK_END)
                stream.readline()
            lines = stream.read(window).splitlines()
            if stream.tell() != info.st_size:
                return None
        prompt = None
        started = context = finished = goal_status = False
        for line in lines:
            entry = json.loads(line)
            kind, data = entry['type'], entry['payload']
            if kind == 'event_msg' and data.get('type') == 'task_started':
                if started:
                    return None
                started = data.get('turn_id') == turn
            elif not started:
                continue
            elif kind == 'event_msg' and data.get('type') in (
                    'task_complete', 'turn_aborted', 'turn_failed', 'turn_interrupted'):
                return None
            elif kind == 'turn_context':
                if data.get('turn_id') != turn or data.get('cwd') != project:
                    return None
                context = True
            elif kind == 'response_item' and data.get('type') == 'message':
                if data.get('role') == 'user':
                    part, = data['content']
                    text = part['text']
                    metadata = data.get('internal_chat_message_metadata_passthrough') or {}
                    kinds = metadata.get('content_item_kinds')
                    # Desktop can place a status notification on either side of turn_context.
                    # Its own turn ID can differ. The following user request must match this turn.
                    if kinds == ['user.goal']:
                        if (prompt or goal_status or part.get('type') != 'input_text'
                                or not text.startswith('<codex_internal_context source="user_goal">')
                                or not text.rstrip().endswith('</codex_internal_context>')):
                            return None
                        goal_status = True
                        continue
                    if not context and not metadata and text.startswith(('<codex_internal_context ', '<environment_context>')):
                        continue
                    if goal_status and (kinds != ['user.text'] or metadata.get('turn_id') != turn):
                        return None
                    if (not context or prompt or finished or part.get('type') != 'input_text'
                            or not text.strip() or text.startswith(('<codex_internal_context', '<environment_context>'))):
                        return None
                    prompt = text
                elif data.get('role') == 'assistant' and data.get('phase') == 'final_answer':
                    part, = data['content']
                    text = part['text']
                    if (not prompt or finished or part.get('type') != 'output_text'
                            or (text != answer and _visible_answer(text) != answer)):
                        return None
                    finished = True
        return prompt if finished else None
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None
