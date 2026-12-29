"""Reconcile local Codex text without inferring native hook evidence."""
from contextlib import contextmanager, nullcontext
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from time import monotonic, time

from scripts import learning, learning_codex_continuity as continuity, learning_home


def _policy(project, profile, *, live=False, denial=None, recheck=False, priority_only=False):
    # A Goal recheck can run under the journal writer lock. Selection and
    # exclusions come from the approved rules, without reopening skill trees.
    config = learning.config_for(project, trusted_internal=recheck, _clock_only=priority_only or recheck)
    if not config or config['scope'] != 'project' or 'sessions' not in config['sources']:
        return None
    runner = (config.get('automation') or {}).get('harnesses', {}).get('codex')
    if runner and profile != Path(runner.get('codex_home') or Path.home() / '.codex').resolve():
        if denial is not None:
            # An explicitly enrolled different profile must not fall through
            # to first-use enrollment of this same Desktop project.
            denial['require_typed'] = True
        return None
    if str(config['root']) != project:
        # A live activity or Stop can prove this turn's directory. It cannot
        # establish which policy governed older turns in the subdirectory.
        directory = Path(project)
        if (not live or not directory.is_relative_to(config['root']) or not directory.is_dir()
                or directory.resolve() != directory):
            return None
        config = {**config, 'desktop_workspace': project}
    if priority_only or not runner or config.get('automation_needs_approval'):
        return {**config, 'context_only': True} if live else None
    # Without the original inventory we cannot rule out a read of an excluded skill.
    home = learning_home.home_configuration(config, clock_only=recheck, strict=recheck)
    if any(c and (c.get('excluded_skills') or c.get('excluded_sources') or c.get('selection') != 'all')
           for c in (config, home)):
        return {**config, 'context_only': True} if live else None
    return config


def _capture_state(profile, session):
    root = Path(os.environ.get('PLUGIN_DATA') or profile / 'plugins/data/skillcraft-pnpwin')
    path = root / 'learning-capture' / (sha256(session.encode()).hexdigest() + '.json')
    try:
        state = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict) or not isinstance(state.get('prompt_turns', []), list):
        raise ValueError('Capture state unavailable')
    return state


def recover_stop(project, event, *, details=None):
    details = {} if details is None else details
    if (not isinstance(project, str) or not isinstance(event, dict) or event.get('hook_event_name') != 'Stop'
            or event.get('agent_id') or event.get('agent_type') or not os.environ.get('PLUGIN_DATA')
            or os.environ.get(learning.INTERNAL) == '1'):
        details['reason'] = 'event_rejected'
        return False
    session, turn = event.get('session_id'), event.get('turn_id')
    if not all(isinstance(item, str) and item for item in (session, turn)):
        details['reason'] = 'turn_identity_unverified'
        return False
    profile = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser().resolve()
    config = _policy(project, profile, live=True)
    if not config or config.get('context_only'):
        details['reason'] = 'policy_inactive'
        return False
    try:
        state = _capture_state(profile, session)
    except (OSError, ValueError):
        details['reason'] = 'state_unavailable'
        return False
    if (state.get('pending_turn') == turn or state.get('last_assistant_turn') == turn
            or turn in state.get('prompt_turns', [])):
        details['reason'] = 'already_captured'
        return False
    try:
        stamp = _approval_stamp(config)
    except (OSError, ValueError):
        details['reason'] = 'policy_inactive'
        return False
    pair = _desktop_prompt(event, session, turn, project, profile, stamp, details,
                           prior_root=state.get('learning_root'))
    if not pair:
        return False
    prompt, timing = pair
    return _record_pair(config, profile, session, turn, prompt, _visible_answer(event['last_assistant_message']),
                        stamp, timing=timing, details=details)


def _visible_answer(text):
    # Only a single trailing citation may be missing from the Stop payload.
    start, end = '<oai-mem-citation>', '</oai-mem-citation>'
    if start not in text and end not in text:
        return text
    if text.count(start) == text.count(end) == 1 and text.rstrip().endswith(end):
        return text.split(start)[0]
    return None


def _begin_recovery(db, config, profile, stamp, *, pairs=True):
    if pairs:
        # Load the writer's dependencies before taking the SQLite lock and
        # checking consent. Most interactive scans only advance a cursor.
        from importlib import import_module

        for module in ('learning_history', 'learning_journal', 'learning_observations', 'learning_scheduler'):
            import_module(f'scripts.{module}')

    db.execute('BEGIN IMMEDIATE')
    workspace = config.get('desktop_workspace')
    current = _policy(workspace or str(config['root']), profile, live=bool(workspace or config.get('context_only')))
    if (current and current['root'] == config['root'] and not (pairs and current.get('context_only'))
            and current['fingerprint'] == config['fingerprint'] and _approval_stamp(current) == stamp):
        return current
    return None


def _record_pair(config, profile, session, turn, prompt, answer, stamp, *, timing=None, details=None):
    """Only for verified source pairs. Never change the pending turn, wake a worker or credit a skill."""
    from scripts import learning_scheduler

    if not all(text and text.strip() for text in (prompt, answer)):
        return False
    with learning.connection(config) as db:
        latest = _begin_recovery(db, config, profile, stamp)
        if not latest:
            if details is not None:
                details['reason'] = 'policy_inactive'
            return False
        inserted = _insert_pair(db, config, session, turn, prompt, answer, allow_partial=False, live_stop=True,
                                timing=timing)
        if inserted and learning_scheduler.policy(latest):
            learning_scheduler.record_live_stop(db)
        return inserted


RECOVERED_TEXT = {
    'codex_desktop': 'Recovered Desktop text only. No skill or tool evidence.',
    'codex_cli': 'Recovered CLI text only. No skill or tool evidence.',
}


def _insert_pair(db, config, session, turn, prompt, answer, *, allow_partial, prior=None, live_stop=False,
                 timing=None, cli=False, cli_timeout=False):
    from scripts import learning_journal, learning_scheduler
    from scripts.learning_history import _excerpt
    from scripts.learning_observations import finish_task_prompt, observation_kind, retained_text, save_task_text

    if not all(text and text.strip() for text in (prompt, answer)):
        return False
    extended = learning.retain_task_content(config['automation']) and not observation_kind(prompt, config)
    if not extended and max(len(prompt), len(answer)) > 65536:
        return False
    user, assistant = (retained_text(_excerpt(text, limit=None)) for text in (prompt, answer))
    if not user.strip() or not assistant.strip():
        return False
    key = ('codex', session, turn)
    client = 'codex_cli' if cli else 'codex_desktop'
    rows = {row['role']: row for row in db.execute(
        'SELECT seq,role,excerpt,bindings FROM messages WHERE harness=? AND session=? AND turn=?', key)}
    if ('abandoned' in rows or learning_journal.cancelled(db, key) or len(rows) == 2 or (rows and not allow_partial)
            or ('assistant' in rows and rows['assistant']['bindings'] != '{}')
            or db.execute('SELECT 1 FROM observed_turns WHERE harness=? AND session=? AND turn=?', key).fetchone()):
        return False
    if cli_timeout and rows:
        from scripts.learning_observations import LEGACY_EXCERPT_LIMIT

        if 'user' not in rows:
            return False
        if len(rows['user']['excerpt'] or '') >= LEGACY_EXCERPT_LIMIT:
            full = db.execute('SELECT excerpt FROM task_prompts WHERE seq=?', (rows['user']['seq'],)).fetchone()
            if not full or full[0] != _excerpt(prompt, limit=None):
                return False
    data = (('user', user, prompt, learning.prompt_key(prompt)), ('assistant', assistant, answer, None))
    for role, excerpt, original, _ in data:
        if role in rows and rows[role]['excerpt'] not in (excerpt, retained_text(original)):
            return False
    # A verified current Stop supplies a live signal even if Submit was lost.
    # Scans and explicit imports can only complete the historical record.
    with nullcontext() if live_stop else learning_scheduler.preserve_live_activity(db):
        for role, excerpt, original, case in data:
            if role in rows:
                seq = rows[role]['seq']
                if role == 'user':
                    finish_task_prompt(db, *key, keep=extended)
            else:
                seq = db.execute(
                    'INSERT INTO messages(harness,session,turn,role,bindings,diagnostic,case_key,excerpt) '
                    'VALUES (?,?,?,?,?,?,?,?)',
                    (*key, role, '{}', RECOVERED_TEXT[client], case, excerpt),
                ).lastrowid
            if extended:
                table = 'task_prompts' if role == 'user' else 'task_answers'
                if not db.execute(f'SELECT 1 FROM {table} WHERE seq=?', (seq,)).fetchone():
                    save_task_text(db, seq, role, original, excerpt)
    # Backfill appends to the journal. Arrival order alone cannot establish
    # a reply link. Only a native predecessor can corroborate adjacency.
    from scripts.learning_dialogue import record_target
    record_target(db, *key, prior)
    # A missing Stop may have left an unconfirmed verdict. Reconciliation
    # verifies the pair's text and completion, and never finalizes that verdict.
    db.execute('DELETE FROM pending_feedback WHERE harness=? AND session=? AND turn=?', key)
    db.execute('INSERT INTO observed_turns(harness,session,turn,prompt,answer) VALUES (?,?,?,?,?)',
               (*key, user, assistant))
    learning_journal.record(db, config, key, origin='cli_text' if cli else 'desktop_text',
                            facts={'journal': {**(timing or {}), 'client': client}}, feedback=False)
    return True


UUID = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
MAX_RECORD_BYTES = 16 * 1024 * 1024
SCAN_SLICE_SECONDS = 0.65
ABORTED = {'turn_aborted', 'turn_failed', 'turn_interrupted'}
CURSOR = """CREATE TABLE IF NOT EXISTS codex_recovery_cursor (
    source TEXT PRIMARY KEY, position INTEGER NOT NULL, latest TEXT, progress TEXT NOT NULL
)"""


def _record_order(db, session, targets):
    """Keep local reply edges only when an endpoint was recovered as text."""
    if not targets:
        return
    recovered = {row[0] for row in db.execute(
        "SELECT turn FROM messages WHERE harness='codex' AND session=? AND diagnostic IN (?,?)",
        (session, *RECOVERED_TEXT.values()))}
    if not recovered:
        return
    db.execute("""CREATE TABLE IF NOT EXISTS codex_dialogue_order (
        session TEXT NOT NULL, turn TEXT NOT NULL, previous TEXT, PRIMARY KEY(session, turn))""")
    db.executemany("INSERT OR REPLACE INTO codex_dialogue_order VALUES (?,?,?)",
                   ((session, turn, previous) for turn, previous in targets.items()
                    if turn in recovered or previous in recovered))


def _seconds(value):
    if not isinstance(value, str):
        return None
    try:
        # Native rollouts use an explicit UTC offset.
        stamp = datetime.fromisoformat(value)
        return stamp.timestamp() if stamp.tzinfo else None
    except (OSError, OverflowError, ValueError):
        return None


def _matches_turn(data, session, turn, *, require_root=False):
    native = data.get('turn_attribution', {})
    return (isinstance(native, dict) and data.get('turn_id') == turn
            and data.get('root_turn_id', None if require_root else turn) == turn
            and data.get('thread_id', session) == session and data.get('session_id', session) == session
            and not data.get('parent_turn_id') and not data.get('initiating_agent_path')
            and native.get('turn_id', turn) == turn and native.get('root_turn_id', turn) == turn
            and not native.get('parent_turn_id') and not native.get('initiating_agent_path'))


def _approval_stamp(config):
    from scripts.learning_defaults import PREFERENCES, RECORD

    marker = config['state'] / (RECORD if config['managed_defaults'] else 'enabled')
    preference = Path.home().resolve() / PREFERENCES
    if marker.is_symlink() or preference.is_symlink():
        raise ValueError('Unsafe approval marker')
    return max(marker.stat().st_mtime, preference.stat().st_mtime if preference.exists() else 0)


@contextmanager
def _open_rollout(event, session, profile, *, allow_archive=False):
    path = Path(event['transcript_path'])
    archived = profile / 'archived_sessions'
    root = archived if allow_archive and path.parent == archived else profile / 'sessions'
    if (root.resolve(strict=True) != root or not path.is_absolute()
            or path.resolve(strict=True) != path or not path.is_relative_to(root)
            or not path.name.startswith('rollout-') or not path.name.endswith(f'-{session}.jsonl')):
        raise ValueError('Unrecognized rollout path')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('Unsafe rollout file')
        header = stream.readline(256 * 1024)
        first = json.loads(header)
        meta = first['payload']
        if first['type'] != 'session_meta' or meta['id'] != session or meta.get('parent_thread_id'):
            raise ValueError('Unrecognized rollout source')
        source = sha256(b'\0'.join([os.fsencode(path), str(info.st_dev).encode(), str(info.st_ino).encode(), header]))
        yield stream, info.st_size, source.hexdigest(), meta


@contextmanager
def _native_rollout(event, session, project, profile, *, terminal_only=False):
    # Keep the separately approved foreground-completion reader bound to its original workspace.
    with _open_rollout(event, session, profile) as (stream, size, source, meta):
        origin = meta.get('originator'), meta.get('source')
        desktop = origin == ('Codex Desktop', 'vscode')
        if (meta['cwd'] != project or (terminal_only and meta.get('session_id', session) != session)
                or (not terminal_only and (not desktop or meta.get('thread_source') != 'user'))
                or (terminal_only and not desktop and origin not in {('codex_exec', 'exec'), ('codex_cli_rs', 'cli')})):
            raise ValueError('Unrecognized rollout source')
        yield stream, size, source


@contextmanager
def _desktop_rollout(event, session, project, profile, *, allow_archive=False, route=None, allow_cli=False):
    with _open_rollout(event, session, profile, allow_archive=allow_archive) as (stream, size, source, meta):
        origin = meta.get('originator'), meta.get('source')
        opening = meta.get('cwd')
        thread_source = meta.get('thread_source')
        cli = allow_cli and origin in {('codex_exec', 'exec'), ('codex_cli_rs', 'cli')}
        if (cli and (thread_source != 'user' or opening != project)
                or not cli and origin != ('Codex Desktop', 'vscode')
                or meta.get('forked_from_id') or meta.get('session_id', session) != session
                or thread_source not in ('user', 'voice') or not isinstance(opening, str)
                or not Path(opening).is_absolute()):
            raise ValueError('Unrecognized rollout source')
        strict = thread_source == 'voice' or opening != project
        if route is not None:
            route['provider'] = meta.get('model_provider')
            route['cli'] = cli
            state = _capture_state(profile, session)
            if cli and origin == ('codex_exec', 'exec'):
                pending = state.get('cli_timeout')
                route['exec'] = pending if isinstance(pending, dict) else {}
            # A pre-upgrade hook could have captured later turns under an
            # earlier project. Never copy those into a second journal.
            if state.get('learning_root') not in (None, route.get('owner', project)):
                strict = True
                route['reserved'] = set(state.get('prompt_turns', []))
                route['reserved'].update((state.get('last_assistant_turn'), state.get('pending_turn')))
        yield stream, size, source, strict


def _injected_context(kinds, *, before_context=False):
    """Desktop may combine startup metadata or append selected skill instructions."""
    allowed = ('agents_md.instructions', 'environments.environment_context', 'skills.selected_skill_instructions')
    if before_context:
        allowed += ('host_skills.instructions', 'permissions.instructions')
    return isinstance(kinds, list) and bool(kinds) and all(kind in allowed for kind in kinds)


def _request_metadata(metadata, turn):
    if not metadata:
        return True
    kinds = metadata.get('content_item_kinds')
    return (metadata.get('turn_id') == turn and isinstance(kinds, list) and bool(kinds)
            and all(kind in ('user.text', 'user.image', 'user.file') for kind in kinds))


def _composer_text(metadata, turn):
    return metadata.get('turn_id') == turn and metadata.get('content_item_kinds') == ['user.text']


def _start_details(row, data, stamp, session, identity, *, strict, priority_only=False, continuation=False,
                   cli_exec=False):
    started = data.get('started_at')
    timestamp = _seconds(row.get('timestamp'))
    native = data.get('turn_attribution')
    if (not isinstance(native, dict) or not _matches_turn(data, session, identity, require_root=strict)
            or strict and (native.get('turn_id') != identity or native.get('root_turn_id') != identity)):
        return None, 'turn_identity_unverified'
    triggers = ('composer', 'queue', 'artifact_comment', 'plan_implementation')
    if strict:
        # A voice start may pause background work. It never authorizes learning from audio.
        triggers = ('composer', 'voice') if priority_only else ('composer',)
    if continuation and not strict:
        triggers = ('goal',)
    if cli_exec:
        triggers = ('exec',)
    if native.get('turn_trigger') not in triggers:
        return None, 'non_composer_input'
    if type(started) not in (float, int) or timestamp is None or not 0 < started <= timestamp:
        return None, 'timestamps_unverified'
    if timestamp < stamp or started < int(stamp):
        return None, 'before_approval'
    if started < stamp:
        # A precise start before consent always wins. The ordinary Desktop
        # reader accepts native whole seconds refined by the event timestamp.
        # Do not extend that assumption to a newly supported scope.
        if isinstance(started, float):
            return None, 'before_approval'
        if strict:
            return None, 'timestamps_unverified'
    return int(started * 1000), None


class DesktopTurn:
    def __init__(self, identity, valid, context=False, prompt=None, answer=None, attachment=False,
                 reason=None, started=None, strict=False, owner_text=False, continuation=False, goal_context=False):
        self.identity = identity
        self.valid = valid
        self.context = context
        self.prompt = [] if prompt is None else prompt
        self.answer = answer
        self.attachment = attachment
        self.reason = reason
        self.started = started
        self.strict = strict
        self.owner_text = owner_text
        self.continuation = continuation
        self.goal_context = goal_context

    def reject(self, reason):
        self.valid = False
        self.reason = self.reason or reason

    def consume(self, kind, data, session, project, offset):
        if not self.valid:
            return
        if kind == 'turn_context':
            cwd = data.get('cwd')
            if not _matches_turn(data, session, self.identity):
                self.reject('turn_identity_unverified')
            elif not isinstance(cwd, str) or not Path(cwd).is_absolute():
                self.reject('workspace_unverified')
            elif cwd != project:
                self.reject('workspace_unverified' if self.context else 'workspace_mismatch')
            else:
                self.context = True
        elif kind == 'response_item' and data.get('type') == 'message':
            if data.get('role') == 'user':
                self.read_prompt(data, offset)
            elif data.get('role') == 'assistant' and data.get('phase') == 'final_answer':
                content = data.get('content')
                if (not self.context or not (self.prompt or self.continuation)
                        or self.continuation and (data.get('internal_chat_message_metadata_passthrough') or {}).get(
                            'turn_id') != self.identity
                        or self.answer or not isinstance(content, list)
                        or not content or any(not isinstance(part, dict) or part.get('type') != 'output_text'
                                              or not isinstance(part.get('text'), str) for part in content)):
                    self.valid = False
                else:
                    if _visible_answer(''.join(part['text'] for part in content)):
                        self.answer = offset
                    else:
                        self.valid = False

    def read_prompt(self, data, offset):
        metadata = data.get('internal_chat_message_metadata_passthrough') or {}
        kinds = metadata.get('content_item_kinds')
        content = data.get('content')
        if not isinstance(content, list) or not all(isinstance(part, dict) for part in content):
            self.valid = False
            return
        if kinds == ['user.goal'] or _injected_context(kinds, before_context=not self.context):
            return
        if self.continuation:
            if continuity.metadata(data, 'goal.internal_context', 'harness', turn=self.identity):
                self.goal_context = True
            else:
                self.valid = False
            return
        if not self.context and not metadata and len(content) == 1:
            preamble = content[0].get('text')
            if isinstance(preamble, str) and preamble.startswith(('<codex_internal_context ', '<environment_context>')):
                return
        if not self.context or self.answer or not _request_metadata(metadata, self.identity):
            self.reject('workspace_unverified' if not self.context else 'prompt_provenance_unverified')
            return
        if self.strict and (self.prompt or not _composer_text(metadata, self.identity) or len(content) != 1):
            self.reject('prompt_provenance_unverified')
            return
        text_found = False
        for part in content:
            text = part.get('text')
            if (part.get('type') == 'input_text' and isinstance(text, str) and text.strip()
                    and not text.startswith(('<codex_internal_context', '<environment_context>'))):
                text_found = True
            elif not self.strict and metadata and part.get('type') in {'input_image', 'input_file'}:
                self.attachment = True
            else:
                self.reject('prompt_provenance_unverified')
        if text_found:
            self.owner_text = (not self.prompt and len(content) == 1 and not self.attachment
                               and continuity.metadata(data, 'user.text', 'user', turn=self.identity))
            self.prompt.append(offset)

    def complete(self, stream, end, *, owner_terminal=None):
        """Materialize selected text only after observing native completion."""
        if not (self.valid and self.context and self.prompt and self.answer):
            return None
        from scripts.codex_history import is_suggestion_request

        try:
            def parts(offset, part_type):
                if type(offset) is not int or not 0 < offset < end:
                    raise ValueError('Invalid rollout message position')
                stream.seek(offset)
                row = json.loads(stream.readline(MAX_RECORD_BYTES + 1))
                if owner_terminal is not None and offset == self.answer:
                    metadata = row['payload'].get('internal_chat_message_metadata_passthrough') or {}
                    if metadata.get('turn_id') != self.identity:
                        self.reject('turn_identity_unverified')
                        return []
                return [part['text'] for part in row['payload']['content'] if part.get('type') == part_type]

            prompt = '\n\n'.join(text for offset in self.prompt for text in parts(offset, 'input_text'))
            if is_suggestion_request(prompt):
                self.reject('generated_input')
                return None
            answer = _visible_answer(''.join(parts(self.answer, 'output_text')))
            if owner_terminal is not None:
                reported = owner_terminal.get('last_agent_message')
                if not isinstance(reported, str) or _visible_answer(reported) != answer:
                    self.reject('turn_incomplete')
                    return None
            return (self.identity, prompt, answer, self.attachment) if prompt and answer else None
        finally:
            stream.seek(end)


def _scan(stream, size, offset, latest, stamp, session, project, current, *, strict=False, reserved=(), context_only=False,
          progress=None, targets=None, reasons=None, goal=None, cli=None):
    """Scan a bounded slice. The optional checkpoint contains byte positions, never message text."""
    stop = monotonic() + SCAN_SLICE_SECONDS
    stream.seek(offset)
    active = DesktopTurn(**progress['active']) if progress and progress.get('active') else None
    # Keep optional metadata outside the turn constructor for older readers.
    token = progress.pop('cli_submit', None) if progress else None
    clip = progress.get('clip', False) if progress else False
    predecessor = progress.get('predecessor') if progress else None
    moved = bool(progress and progress.get('moved'))

    def checkpoint(position, more):
        if progress is not None:
            progress.update(active=vars(active) if active else None, clip=clip, predecessor=predecessor)
            if active and token:
                progress['cli_submit'] = token
            if moved:
                progress['moved'] = True
        return position, latest, pairs, skipped, more

    pairs = []
    skipped = 0
    retained_chars = 0

    def skip(reason):
        nonlocal skipped
        skipped += 1
        if reasons is not None:
            reasons[reason] = reasons.get(reason, 0) + 1

    while stream.tell() < size:
        row_start = stream.tell()
        if row_start > offset and monotonic() >= stop:
            return checkpoint(row_start if progress is not None else offset, True)
        if clip:
            line = stream.readline(min(256 * 1024, size - row_start))
            clip = not line.endswith(b'\n')
            continue
        line = stream.readline(min(MAX_RECORD_BYTES + 1, size - row_start))
        if not line.endswith(b'\n'):
            if len(line) <= MAX_RECORD_BYTES:
                return checkpoint(row_start if progress is not None else offset, True)
            # Ignore a clipped row and resume draining it on subsequent events.
            clip = True
            predecessor = None
            if goal:
                goal.invalidate()
            if active:
                active.reject('transcript_rejected')
            else:
                skip('transcript_rejected')
            continue
        try:
            if context_only and b'"turn_context"' not in line:
                continue
            row = json.loads(line)
            kind, data = row['type'], row['payload']
            if context_only:
                # Remember only whether the workspace changed.
                if kind == 'turn_context' and data.get('cwd') != project:
                    moved = True
                    return checkpoint(size, False)
                continue
            event = data.get('type') if kind == 'event_msg' else None
            if goal and event == 'thread_goal_updated':
                if active and token:
                    active.reject('non_composer_input')
                goal.update(data, session, active, stream, stream.tell(), _visible_answer)
            elif goal and event == 'thread_goal_cleared' and data.get('threadId') == session:
                goal.invalidate()
            if goal and kind == 'response_item':
                goal.consume(data, active)
            if event == 'task_started':
                if active:
                    if goal:
                        goal.invalidate()
                    skip(active.reason or 'turn_incomplete')
                    predecessor = None
                offset = row_start
                identity = data.get('turn_id')
                token = None
                if not isinstance(identity, str) or not UUID.fullmatch(identity):
                    active = DesktopTurn(None, False, reason='turn_identity_unverified')
                    continue
                trigger = (data.get('turn_attribution') or {}).get('turn_trigger')
                linked = bool(goal and goal.value and goal.value['status'] == 'active' and trigger == 'goal')
                # SessionStart can consume the start before Submit. Retain
                # the checked position, but issue a receipt only on Submit.
                if cli and (cli['startup'] or current == identity) and trigger == 'exec' and not moved:
                    token = continuity.digest(f"{cli['source']}:{identity}:{row_start}")
                typed = strict or moved or bool(token)
                started, reason = _start_details(row, data, stamp, session, identity, strict=typed,
                                                 continuation=linked, cli_exec=bool(token))
                if linked:
                    goal.open(identity)
                active = DesktopTurn(identity, reason is None, reason=reason, started=started, strict=typed,
                                     continuation=linked)
            elif active and event in ({'task_complete'} | ABORTED):
                if not _matches_turn(data, session, active.identity, require_root=active.strict):
                    active.reject('turn_identity_unverified')
                    continue
                # Only a Submit reserves its current turn for the direct Stop.
                latest = active.identity
                if event == 'task_complete' and data.get('error') is not None:
                    active.reject('turn_incomplete')
                if active.continuation:
                    end = stream.tell()
                    reported = data.get('last_agent_message')
                    if (event == 'task_complete' and active.valid and active.context and active.goal_context
                            and active.answer and isinstance(reported, str) and goal.value
                            and _visible_answer(reported) == _visible_answer(
                                continuity.message(stream, active.answer, end, 'output_text'))):
                        goal.value.update(result=(active.identity, active.answer), running=None)
                        goal.result(stream, end, _visible_answer)
                    elif goal and goal.value and event in ABORTED:
                        goal.value.update(result=None, running=None)
                        goal.result(stream, end, _visible_answer)
                    elif goal:
                        goal.invalidate()
                    # Preserve adjacency for a real follow-up. Eligibility
                    # checks still exclude withdrawn or incomplete results.
                    predecessor = goal.value['owner'] if goal.value and goal.value['result'] else None
                    active = None
                elif event == 'task_complete' and active.identity != current:
                    finished, active = active, None
                    if finished.identity in reserved:
                        finished.reject('already_captured')
                    stamp_at = _seconds(row.get('timestamp'))
                    if finished.strict and (stamp_at is None or finished.started is None or stamp_at * 1000 < finished.started):
                        finished.reject('timestamps_unverified')
                    owner = goal and goal.value and goal.value['owner'] == finished.identity
                    if token and not (cli and cli['timeout'].get('turn') == finished.identity
                                      and finished.owner_text and not moved):
                        finished.reject('non_composer_input')
                    terminal = data if owner or token else None
                    pair = finished.complete(stream, stream.tell(), owner_terminal=terminal)
                    if pair and token and continuity.digest(token + pair[1]) != cli['timeout'].get('marker'):
                        finished.reject('prompt_provenance_unverified')
                        pair = None
                    if pair:
                        if owner:
                            # Creation and the owner's terminal may straddle a
                            # cursor. Record the owner even while still active
                            # so CLI recovery can save its pair in this scan.
                            goal.value['result'] = (finished.identity, finished.answer)
                            goal.result(stream, stream.tell(), _visible_answer)
                        timing = ({'started_at_ms': finished.started, 'finished_at_ms': int(stamp_at * 1000)}
                                  if finished.strict else {})
                        pairs.append((*pair, timing))
                        if token:
                            cli['recovered'] = pairs[-1]
                        if targets is not None:
                            targets[pair[0]] = predecessor
                        predecessor = pair[0]
                        retained_chars += len(pair[1]) + len(pair[2])
                    else:
                        if owner:
                            goal.invalidate()
                        predecessor = None
                        skip(finished.reason or ('workspace_unverified' if not finished.context else 'turn_incomplete'))
                elif event == 'task_complete':
                    return checkpoint(row_start if progress is not None else offset, True)
                else:
                    if goal and goal.value and goal.value['owner'] == active.identity:
                        goal.invalidate()
                    predecessor = None
                active = None
            elif active:
                if kind == 'turn_context' and isinstance(data.get('cwd'), str) and data['cwd'] != project:
                    # A return to the opening workspace still needs explicit typed provenance.
                    moved = True
                if (token and active.context and kind == 'response_item' and data.get('type') == 'message'
                        and data.get('role') in ('user', 'assistant')
                        and not (cli and cli['timeout'].get('turn') == active.identity)):
                    active.reject('non_composer_input')
                active.consume(kind, data, session, project, row_start)
        except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
            if goal:
                goal.invalidate()
            predecessor = None
            if active:
                active.reject('transcript_rejected')
            else:
                skip('transcript_rejected')
        if not active:
            offset = stream.tell()
            if retained_chars >= 1024 * 1024 and offset < size:
                return checkpoint(offset, True)
    return checkpoint(stream.tell() if progress is not None else offset, False)


def reconcile(project, event):
    """Fill approved gaps in a verified Codex session."""
    if (not isinstance(project, str) or not isinstance(event, dict)
            or event.get('hook_event_name') not in {'SessionStart', 'UserPromptSubmit', 'Stop'}
            or event.get('agent_id') or event.get('agent_type') or event.get('cwd') != project
            or event.get('stop_hook_active') is True or not os.environ.get('PLUGIN_DATA')
            or os.environ.get(learning.INTERNAL) == '1'):
        return {'status': 'event_rejected'}
    session = event.get('session_id')
    if not isinstance(session, str) or not UUID.fullmatch(session):
        return {'status': 'event_rejected'}
    if not isinstance(event.get('transcript_path'), str):
        return {'status': 'transcript_unavailable'}
    profile = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser().resolve()
    return _reconcile(project, event, session, profile)


def _reconcile(project, event, session, profile, *, expected_source=None, now=None):
    denial = {'status': 'policy_inactive'}
    priority_only = event.get('priority_only') is True
    config = _policy(project, profile, live=expected_source is None and
                     event['hook_event_name'] in {'UserPromptSubmit', 'Stop'},
                     denial=denial, priority_only=priority_only)
    if not config:
        return denial
    try:
        stamp = _approval_stamp(config)
    except (OSError, ValueError):
        return {'status': 'policy_inactive'}
    live_submit = priority_recorded = False
    try:
        route = {'owner': str(config['root'])}
        with _desktop_rollout(event, session, project, profile, route=route, allow_cli=True) as (stream, size, native, strict):
            from scripts.learning_codex_terminal import pending_activity, scoped_activity

            live_desktop = expected_source is None and not route.get('cli')
            live_submit = live_desktop and event['hook_event_name'] == 'UserPromptSubmit'
            if priority_only:
                if live_desktop and event['hook_event_name'] in {'UserPromptSubmit', 'Stop'}:
                    pending_activity(config, event, route['provider'])
                return {'status': 'scan_pending', 'require_typed': True}
            if live_desktop and event['hook_event_name'] == 'Stop':
                try:
                    pending_activity(config, event, route['provider'])
                except OSError:
                    pass  # A later terminal check can still retire the hold.

            context_only = bool(config.get('context_only') or config.get('desktop_workspace'))
            source = continuity.source_key(config, stamp, native, strict=strict, context_only=context_only)
            if expected_source is not None and expected_source != source:
                return {'status': 'transcript_rejected'}
            # Never spend the interactive hook deadline waiting for a writer.
            with learning.connection(config, **({'timeout': 0} if live_submit else {})) as db:
                if live_submit:
                    # Check the writer before scanning. A moved or voice-origin
                    # turn is already known to need a metadata-only reservation.
                    db.execute('BEGIN IMMEDIATE')
                    recorded = strict and scoped_activity(db, config, event, route['provider'])
                    db.commit()
                    priority_recorded = recorded
                db.execute(CURSOR)
                cursor = db.execute('SELECT position,latest,progress FROM codex_recovery_cursor WHERE source=?',
                                    (source,)).fetchone()
                start = stream.tell()
                position, latest, saved_progress = (
                    cursor if cursor and start <= cursor['position'] <= size else (start, None, '{}'))
                progress = json.loads(saved_progress)
                targets = {}
                reasons = {}
                goal = continuity.Goal(progress.pop('goal', None)) if not strict and not context_only else None
                # A resume can name the last turn. A late or empty Stop can arrive
                # after task_complete. Neither is waiting for a future direct Stop.
                current = event.get('turn_id') if event['hook_event_name'] == 'UserPromptSubmit' else None
                cli = None
                if 'exec' in route and expected_source is None and not strict and not context_only:
                    cli = dict(source=source, timeout=route['exec'], startup=event['hook_event_name'] == 'SessionStart')
                offset, latest, pairs, skipped, more = _scan(
                    stream, size, position, latest, stamp, session, project, current,
                    strict=strict, reserved=route.get('reserved', ()), context_only=context_only,
                    progress=progress, targets=targets, reasons=reasons, goal=goal, cli=cli)
                require_typed = strict or more or bool(progress.get('moved'))
                if goal and goal.value:
                    progress['goal'] = goal.value
                if not _begin_recovery(db, config, profile, stamp, pairs=bool(pairs)):
                    return {'status': 'policy_inactive', 'require_typed': True}
                # Another callback may have advanced the same cursor while this one scanned.
                saved = db.execute('SELECT position FROM codex_recovery_cursor WHERE source=?', (source,)).fetchone()
                stale = bool(saved and saved['position'] > offset)
                if live_desktop and not priority_recorded and (require_typed or stale or event['hook_event_name'] == 'Stop'):
                    scoped_activity(db, config, event, route['provider'])
                if stale:
                    return {'status': 'scan_pending', 'require_typed': True}
                recovered = attachments = 0
                for pair in pairs:
                    identity, prompt, answer, attachment, timing = pair
                    retry = cli is not None and cli.get('recovered') is pair
                    if route.get('cli') and not retry and (not goal or identity not in goal.changes):
                        continue
                    if _insert_pair(db, config, session, identity, prompt, answer, allow_partial=True,
                                    prior=targets.get(identity), timing=timing, cli=route['cli'], cli_timeout=retry):
                        recovered += 1
                        attachments += attachment
                _record_order(db, session, targets)
                if goal and goal.changes:
                    continuity.save(db, config, session, source, stamp, goal.changes)
                if goal and goal.value:
                    if targets and goal.value['status'] == 'complete':
                        from scripts.learning_activity import resume_replies

                        resume_replies(db, session, targets, goal.value['owner'])
                    continuity.watch(db, source, session, event['transcript_path'], time() if now is None else now)
                elif expected_source is not None or goal and goal.changes:
                    continuity.unwatch(db, source)
                db.execute('INSERT OR REPLACE INTO codex_recovery_cursor VALUES (?,?,?,?)',
                           (source, offset, latest, json.dumps(progress)))
    except sqlite3.OperationalError as error:
        if not live_submit or (getattr(error, 'sqlite_errorcode', 0) & 255) not in (
                sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        if not priority_recorded:
            pending_activity(config, event, route['provider'])
        return {'status': 'scan_pending', 'require_typed': True}
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return {'status': 'transcript_rejected'}
    if context_only:
        return {'status': 'policy_inactive', 'require_typed': require_typed}
    active = progress.get('active') or {}
    continuing = active.get('continuation') and active.get('identity') == event.get('turn_id')
    reserved = (cli and current and not require_typed and active.get('valid') and active.get('context')
                and active.get('identity') == current and progress.get('cli_submit') and not active.get('answer'))
    return {'status': 'scan_pending' if more else 'reconciled', 'recovered': recovered,
            'skipped': skipped, 'attachments': attachments, 'latest': latest,
            **({'cli_submit': progress['cli_submit']} if reserved else {}),
            **({'goal_continuation': True} if continuing else {}),
            **({'require_typed': True} if require_typed else {}),
            **({'skip_reasons': reasons} if reasons else {})}


def _desktop_prompt(event, session, turn, project, profile, stamp, details, *, prior_root):
    """Match a live Stop to a single prompt in the latest native Desktop turn."""
    from scripts.codex_history import is_suggestion_request

    answer = event.get('last_assistant_message')
    if (event.get('stop_hook_active') is not False or event.get('cwd') != project
            or not isinstance(answer, str) or not answer.strip() or not _visible_answer(answer)
            or not all(re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', x) for x in (session, turn))):
        details['reason'] = 'event_rejected'
        return None
    try:
        with _desktop_rollout(event, session, project, profile) as (stream, size, _, strict):
            strict = strict or event.get('require_typed') is True
            if prior_root is None and not strict:
                details['reason'] = 'workspace_unverified'
                return None
            strict = strict or prior_root != project
            # A clipped start is ambiguous. Do not recover it from adjacent turns.
            window = 8 * 1024 * 1024
            if size - stream.tell() > window:
                # The clipped prefix cannot establish an unchanged workspace.
                strict = True
                stream.seek(-window, os.SEEK_END)
                stream.readline()
            lines = stream.read(window).splitlines()
            if stream.tell() != size:
                details['reason'] = 'transcript_rejected'
                return None
        prompt = None
        started_at = None
        started = context = finished = goal_status = False
        details['reason'] = 'turn_incomplete'
        for line in lines:
            entry = json.loads(line)
            kind, data = entry['type'], entry['payload']
            if kind == 'event_msg' and data.get('type') == 'task_started':
                if started:
                    return None
                started = data.get('turn_id') == turn
                if started:
                    started_at, reason = _start_details(entry, data, stamp, session, turn, strict=strict)
                    if reason:
                        details['reason'] = reason
                        return None
            elif not started:
                if kind == 'turn_context' and data.get('cwd') != project:
                    strict = True
                continue
            elif kind == 'event_msg' and data.get('type') in (
                    'task_complete', 'turn_aborted', 'turn_failed', 'turn_interrupted'):
                return None
            elif kind == 'turn_context':
                if not _matches_turn(data, session, turn):
                    details['reason'] = 'turn_identity_unverified'
                    return None
                cwd = data.get('cwd')
                if cwd != project:
                    details['reason'] = ('workspace_unverified' if context or not isinstance(cwd, str)
                                         or not Path(cwd).is_absolute() else 'workspace_mismatch')
                    return None
                context = True
            elif kind == 'response_item' and data.get('type') == 'message':
                if data.get('role') == 'user':
                    metadata = data.get('internal_chat_message_metadata_passthrough') or {}
                    kinds = metadata.get('content_item_kinds')
                    if _injected_context(kinds, before_context=not context):
                        continue
                    part, = data['content']
                    text = part['text']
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
                    if not _request_metadata(metadata, turn) or (goal_status and kinds != ['user.text']):
                        details['reason'] = 'prompt_provenance_unverified'
                        return None
                    if strict and not _composer_text(metadata, turn):
                        details['reason'] = 'prompt_provenance_unverified'
                        return None
                    if (not context or prompt or finished or part.get('type') != 'input_text'
                            or not text.strip() or text.startswith(('<codex_internal_context', '<environment_context>'))):
                        details['reason'] = 'workspace_unverified' if not context else 'prompt_provenance_unverified'
                        return None
                    prompt = text
                elif data.get('role') == 'assistant' and data.get('phase') == 'final_answer':
                    part, = data['content']
                    text = part['text']
                    if (not prompt or finished or part.get('type') != 'output_text'
                            or (text != answer and _visible_answer(text) != answer)):
                        return None
                    finished = True
        if finished and prompt:
            if is_suggestion_request(prompt):
                details['reason'] = 'generated_input'
                return None
            details.pop('reason', None)
            return prompt, {'started_at_ms': started_at} if strict else {}
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        details['reason'] = 'transcript_rejected'
    return None


def diagnostics(project):
    """Return recent allowlisted diagnostics for this project only."""
    data = os.environ.get('PLUGIN_DATA')
    if not data:
        profile = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser().resolve()
        data = profile / 'plugins/data/skillcraft-pnpwin'
    path = Path(data).resolve() / 'learning-capture/diagnostics.jsonl'
    scope = sha256(os.fsencode(Path(project).resolve())).hexdigest()
    recent = []
    try:
        if path.resolve(strict=True) != path:
            return recent
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                return recent
            data = stream.read(129 * 1024)
    except (OSError, RuntimeError, ValueError):
        return recent
    stages = {'hook', 'inventory', 'prompt', 'stop', 'abandon', 'orphan_stop', 'reconcile', 'tool'}
    reasons = {
        'timeout', 'nonzero_exit', 'launch_failed', 'invalid_receipt', 'invalid_payload',
        'script_unavailable', 'capture_failed', 'not_inserted', 'python_unavailable', 'python_3_11_required',
        'python_3_14_required', 'python_requirement_unavailable', 'state_unavailable',
        'event_rejected', 'transcript_unavailable', 'policy_inactive', 'transcript_rejected',
        'scan_pending', 'reconciled', 'recovered', 'skipped',
        'already_captured', 'before_approval', 'generated_input', 'non_composer_input',
        'prompt_provenance_unverified', 'timestamps_unverified', 'turn_identity_unverified',
        'turn_incomplete', 'workspace_mismatch', 'workspace_unverified',
    }
    for line in data.splitlines():
        try:
            row = json.loads(line)
            if (row.get('scope') != scope or row.get('stage') not in stages or row.get('reason') not in reasons
                    or _seconds(row.get('at')) is None):
                continue
            entry = {key: row[key] for key in ('at', 'stage', 'reason')}
            entry.update({key: row[key] for key in ('recovered', 'skipped', 'attachments')
                          if type(row.get(key)) is int and row[key] >= 0})
            recent.append(entry)
        except (AttributeError, TypeError, UnicodeError, ValueError):
            continue
    return recent[-20:]
