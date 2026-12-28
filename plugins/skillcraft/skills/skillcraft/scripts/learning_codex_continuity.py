"""Link native Codex Goal checkpoints to an independently captured owner request."""
from hashlib import sha256
import json
import os
from pathlib import Path


TABLE = """CREATE TABLE IF NOT EXISTS codex_continuations (
    session TEXT NOT NULL, owner TEXT NOT NULL, grant TEXT NOT NULL,
    source TEXT NOT NULL, native_turn TEXT, answer TEXT, PRIMARY KEY(session, owner)
)"""
WATCH = """CREATE TABLE IF NOT EXISTS codex_continuation_rollouts (
    source TEXT PRIMARY KEY, session TEXT NOT NULL, path TEXT NOT NULL, checked REAL NOT NULL
)"""
REVIEWABLE = {'paused', 'complete'}


def digest(text):
    return sha256(text.encode()).hexdigest()


def metadata(data, kind, provenance, *, turn=None):
    native = data.get('internal_chat_message_metadata_passthrough') or {}
    entries = native.get('content_item_metadata')
    if type(entries) is not list or len(entries) != 1:
        return False
    origin = entries[0].get('provenance', {})
    return (native.get('content_item_kinds') == [kind]
            and (turn is None or native.get('turn_id') == turn)
            and origin.get('type') == provenance
            and (provenance != 'harness' or origin.get('hook') is False))


def approval(config, stamp):
    return digest(json.dumps([config['fingerprint'], stamp]))


def source_key(config, stamp, native, *, strict=False, context_only=False):
    # Pre-continuity cursors need a clean replay of their enrolled prefix.
    workspace = config.get('desktop_workspace', str(config['root']))
    return digest(f'continuity-v1:{native}:{config["fingerprint"]}:{stamp}:{strict}:{context_only}:{workspace}')


class Goal:
    def __init__(self, value=None):
        self.value = value
        self.changes = {}

    def invalidate(self):
        if self.value:
            self.changes[self.value['owner']] = None
            self.value = None

    def open(self, identity):
        # Progress from an earlier turn cannot pass as this turn's result.
        self.value.update(running=identity, result=None)
        self.changes[self.value['owner']] = None

    def result(self, stream, end, visible):
        goal = self.value
        if not goal:
            return
        answer_turn, offset = goal['result'] or (None, None)
        answer = None
        if goal['status'] in REVIEWABLE and not goal['running'] and offset:
            answer = visible(message(stream, offset, end, 'output_text'))
        self.changes[goal['owner']] = (answer_turn, answer, goal['identity'][1]) if answer else None

    def update(self, record, session, active, stream, end, visible):
        goal = record.get('goal') or {}
        status, created, objective = (goal.get(k) for k in ('status', 'createdAt', 'objective'))
        if (record.get('threadId') != session or goal.get('threadId') != session
                or type(created) is not int or not isinstance(objective, str) or not objective.strip()):
            self.invalidate()
            return
        identity = [created, digest(objective.strip())]
        if not self.value or self.value['identity'] != identity:
            self.invalidate()
            # Native Goal updates omit the originating turn and provenance.
            # Require creation in the same live top-level owner turn and
            # an exact match to its single independently typed request.
            if (status != 'active' or not active or not active.valid or not active.context
                    or not active.owner_text or len(active.prompt) != 1
                    or active.started is None or created < active.started // 1000
                    or goal.get('updatedAt') != created or goal.get('tokensUsed') != 0
                    or goal.get('timeUsedSeconds') != 0
                    or message(stream, active.prompt[0], end, 'input_text').strip() != objective.strip()):
                return
            self.value = dict(identity=identity, owner=active.identity, running=None, result=None, status=status)
        self.value['status'] = status
        if status not in REVIEWABLE | {'active'}:
            self.invalidate()
        else:
            self.result(stream, end, visible)

    def consume(self, data, active):
        if (self.value and active and active.continuation and data.get('type') == 'function_call_output'
                and data.get('namespace') == 'agent' and data.get('name') == 'goal_objective'):
            objective = data.get('output')
            if not isinstance(objective, str) or digest(objective.strip()) != self.value['identity'][1]:
                self.invalidate()
            return
        if not self.value or data.get('type') != 'message' or data.get('role') != 'user':
            return
        if metadata(data, 'user.goal', 'harness'):
            if data.get('content') == [{'type': 'input_text', 'text':
                    '<codex_internal_context source="user_goal">\nUser cleared the goal.\n</codex_internal_context>'}]:
                self.invalidate()
        elif active and not active.continuation and metadata(data, 'user.text', 'user', turn=active.identity):
            # A correction or new task may supersede the work in flight.
            if self.value['status'] != 'complete':
                self.invalidate()


def message(stream, offset, end, part_type):
    from scripts.learning_desktop import MAX_RECORD_BYTES

    if type(offset) is not int or not 0 < offset < end:
        raise ValueError('Invalid rollout message position')
    try:
        stream.seek(offset)
        parts = json.loads(stream.readline(MAX_RECORD_BYTES + 1))['payload']['content']
        return ''.join(part['text'] for part in parts if part.get('type') == part_type)
    finally:
        stream.seek(end)


def _owner_matches(db, session, owner, objective):
    # A live Stop can precede reconciliation. Its turn id alone does not
    # establish that the saved request is the verified Goal objective.
    row = db.execute("""
        SELECT COALESCE(p.excerpt, u.excerpt) FROM observed_turns t
        JOIN messages u USING (harness,session,turn)
        JOIN messages a USING (harness,session,turn)
        LEFT JOIN task_prompts p ON p.seq=u.seq AND p.pending_since IS NULL
        WHERE t.harness='codex' AND t.session=? AND t.turn=?
          AND u.role='user' AND u.excerpt=t.prompt
          AND a.role='assistant' AND a.excerpt=t.answer
    """, (session, owner)).fetchone()
    return bool(row and digest(row[0]) == objective)


def save(db, config, session, source, stamp, changes):
    from scripts import learning, learning_activity
    from scripts.learning_history import _excerpt

    db.execute(TABLE)
    db.execute(WATCH)
    grant = approval(config, stamp)
    for owner, change in changes.items():
        turn = answer = None
        if change and learning.retain_task_content(config['automation']):
            native_turn, text, objective = change
            if len(text) <= 65536 and _owner_matches(db, session, owner, objective):
                turn, answer = native_turn, _excerpt(text, limit=None)
        before = db.execute('SELECT native_turn,answer FROM codex_continuations WHERE session=? AND owner=?',
                            (session, owner)).fetchone()
        db.execute('INSERT OR REPLACE INTO codex_continuations VALUES (?,?,?,?,?,?)',
                   (session, owner, grant, source, turn, answer))
        if answer and (not before or tuple(before) != (turn, answer)):
            learning_activity.enqueue(db, config, 'codex', session, owner, fresh=[], prompt=None,
                                      previous=None, bindings={}, feedback=None, continuation=digest(answer))


def previous(db, session, turn):
    """Return a native reply edge for dialogue context, never a feedback target."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='codex_continuations'").fetchone():
        return None
    row = db.execute("""
        SELECT c.owner FROM codex_continuations c JOIN codex_recovery_cursor k USING (source)
        WHERE c.session=? AND c.answer IS NOT NULL AND c.owner=json_extract(k.progress,'$.predecessor')
          AND json_extract(k.progress,'$.active.identity')=? AND json_extract(k.progress,'$.active.valid')
          AND json_extract(k.progress,'$.active.context') AND json_extract(k.progress,'$.goal.status')='complete'
    """, (session, turn)).fetchone()
    return row[0] if row else None


def _current_stamp(config, profile):
    from scripts import learning_desktop as desktop
    from scripts.learning_scheduler_registry import EnrollmentUnavailable, checking_enrollment

    try:
        # A Home exclusion can change independently of the project grant.
        with checking_enrollment():
            current = desktop._policy(str(config['root']), profile, recheck=True) if profile else None
        if current and current['fingerprint'] == config['fingerprint']:
            return desktop._approval_stamp(current)
    except (OSError, KeyError, TypeError, ValueError, EnrollmentUnavailable):
        return None


def sources(db, config, tables):
    """Use the original owner identity and expose only a current safe checkpoint."""
    if 'codex_continuations' not in tables:
        return {}, set()
    profile = _profile(config)
    return _sources(db, config, profile, _current_stamp(config, profile))


def _sources(db, config, profile, stamp, *, owners=None, rollouts=None):
    from scripts import learning_desktop as desktop

    # Acquire the read snapshot with owner keys only. SQLite can evaluate an
    # answer inside execute(), before Python sees the first row. Keep the keys
    # even on denial so a provisional response cannot replace a held result.
    db.execute('SAVEPOINT goal_sources')
    try:
        if owners:
            # A savepoint alone does not acquire a snapshot. Let a pending
            # writer finish before checking Home, without selecting answers.
            db.execute('SELECT 1 FROM codex_continuations LIMIT 1').fetchone()
        keys = owners or db.execute('SELECT session,owner FROM codex_continuations')
        result = dict.fromkeys(map(tuple, keys))
        if not result or stamp is None or _current_stamp(config, profile) != stamp:
            return result, set()
        query = ('SELECT c.session, c.owner, c.source, c.answer, w.path, k.position FROM codex_continuations c '
                 'LEFT JOIN codex_continuation_rollouts w ON w.source=c.source '
                 'LEFT JOIN codex_recovery_cursor k ON k.source=c.source '
                 'WHERE c.grant=? AND c.answer IS NOT NULL AND w.path IS NOT NULL')
        params = [approval(config, stamp)]
        if owners:
            query += ' AND (c.session,c.owner) IN (' + ','.join('(?,?)' for _ in owners) + ')'
            params.extend(value for key in owners for value in key)
        rows = db.execute(query, params).fetchall()
    finally:
        db.execute('RELEASE goal_sources')

    unread = set()
    for row in rows:
        if _current_stamp(config, profile) != stamp:
            return dict.fromkeys(result), set()
        key = row['session'], row['owner']
        try:
            with desktop._desktop_rollout({'transcript_path': row['path']}, row['session'], str(config['root']),
                                          profile, allow_cli=True) as (stream, size, native, strict):
                if not strict and row['source'] == source_key(config, stamp, native):
                    if row['position'] == size:
                        if rollouts is not None:
                            info = os.fstat(stream.fileno())
                            if info.st_size != size:
                                continue
                            rollouts[Path(row['path'])] = _version(info)
                        result[key] = row['answer']
                    elif row['position'] is not None and row['position'] < size:
                        unread.add(key)
        except (OSError, KeyError, TypeError, ValueError):
            continue
    if rows and _current_stamp(config, profile) != stamp:
        return dict.fromkeys(result), set()
    return result, unread


def _version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _selected(group):
    return {(entry['session'], turn): answer for entry in group
            for turn, answer in entry.get('goal_sources', {}).items()}


def checkpoint_guard(db, config, group):
    """Verify selected answers without a writer and watch their inputs through admission."""
    expected = _selected(group)
    if not expected:
        return lambda: True
    profile = _profile(config)
    stamp = _current_stamp(config, profile)
    rollouts = {}
    current, _ = _sources(db, config, profile, stamp, owners=expected, rollouts=rollouts)
    if stamp is None or current != expected:
        raise ValueError('Selected Goal results are no longer current')

    def unchanged():
        return (_current_stamp(config, profile) == stamp
                and all(path.resolve(strict=True) == path and _version(path.lstat()) == version
                        for path, version in rollouts.items()))

    return unchanged


def checkpoints_current(db, config, group, *, on_commit=None):
    """Recheck only the selected Goal results after acquiring the journal writer."""
    expected = _selected(group)
    if not expected:
        return True
    from scripts.learning_scheduler_registry import WorkerInspection

    if not db.in_transaction:
        if isinstance(db, WorkerInspection):
            db.begin_immediate()
        else:
            db.execute('BEGIN IMMEDIATE')
    profile = _profile(config)
    stamp = _current_stamp(config, profile)
    if stamp is None:
        return False

    def eligible():
        current, _ = _sources(db, config, profile, stamp, owners=expected)
        return current == expected

    if not eligible():
        return False
    # A reader can delay commit while Home changes or the Goal resumes.
    if on_commit is not None:
        on_commit(eligible)
    elif isinstance(db, WorkerInspection):
        db.require_at_commit(eligible)
    return True


def watch(db, source, session, transcript, now):
    db.execute(WATCH)
    db.execute('INSERT OR REPLACE INTO codex_continuation_rollouts VALUES (?,?,?,?)',
               (source, session, str(transcript), now))


def unwatch(db, source):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='codex_continuation_rollouts'").fetchone():
        db.execute('DELETE FROM codex_continuation_rollouts WHERE source=?', (source,))


def _profile(config):
    codex = (config.get('automation') or {}).get('harnesses', {}).get('codex')
    if codex:
        return Path(codex.get('codex_home') or Path.home() / '.codex').resolve()


def poll(config, path, now):
    """Revisit only native rollout paths already bound by a local hook."""
    from scripts import learning_desktop as desktop, learning_scheduler as scheduler

    profile = _profile(config)
    if not profile:
        return
    with scheduler._existing_journal(path, config, read_only=True) as db:
        if not scheduler._table(db, 'codex_continuation_rollouts'):
            return
        entries = db.execute('SELECT source,session,path FROM codex_continuation_rollouts '
                             'ORDER BY checked LIMIT 2').fetchall()
    root = str(config['root'])
    for source, session, transcript in entries:
        restored = desktop._reconcile(root, {'transcript_path': transcript, 'hook_event_name': 'Stop'},
                                      session, profile, expected_source=source, now=now)
        if restored['status'] in {'transcript_rejected', 'policy_inactive'}:
            with scheduler._existing_journal(path, config) as db, db:
                unwatch(db, source)
