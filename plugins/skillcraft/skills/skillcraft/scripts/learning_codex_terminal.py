"""Close an approved Codex foreground hint using only the bound rollout's terminal metadata."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import time

from scripts import learning_desktop as desktop, learning_timing as clock, learning_timing_store as timing


_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}')
_TAIL = 1024 * 1024
_INVALID = (AttributeError, KeyError, OSError, OverflowError, RuntimeError, TypeError, ValueError)


def _profile(config):
    codex = config['automation']['harnesses']['codex']
    return Path(codex.get('codex_home') or Path.home() / '.codex').resolve()


def _approval(config):
    fields = [config['fingerprint'], desktop._approval_stamp(config), str(_profile(config)), str(config['root'])]
    return sha256(json.dumps(fields).encode()).hexdigest()


def _rollout(profile, stamp, session):
    return profile / 'sessions' / stamp[:4] / stamp[5:7] / stamp[8:10] / f'rollout-{stamp}-{session}.jsonl'


def _matches(data, session, turn):
    return (data.get('turn_id') == turn and data.get('root_turn_id', turn) == turn
            and data.get('thread_id', session) == session and data.get('session_id', session) == session
            and not data.get('parent_turn_id'))


def _token(stream, source, grant, turn, position):
    # Also bind the last part of the accepted prefix, in case the same file is rewritten.
    stream.seek(max(0, position - 4096))
    prefix = stream.read(position - stream.tell())
    fields = [source, grant, turn, position]
    return sha256(json.dumps(fields).encode() + prefix).hexdigest()


def _source(event, session, root, profile, scoped):
    if scoped:
        return desktop._desktop_rollout(event, session, root, profile)
    return desktop._native_rollout(event, session, root, profile, terminal_only=True)


def reference(config, session, turn, meta, *, scoped=False):
    """Pin a live, top-level request. Scoped references also carry the native start clock."""
    try:
        if (not desktop.UUID.fullmatch(session) or not desktop.UUID.fullmatch(turn)
                or not isinstance(meta.get('timing'), dict) or meta['timing'].get('live') is not True):
            return
        profile = _profile(config)
        if profile != Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser().resolve():
            return
        path = Path(meta['rollout'])
        stamp = path.name[8:27]
        if not _DATE.fullmatch(stamp) or path != _rollout(profile, stamp, session):
            return
        root = config.get('desktop_workspace', str(config['root'])) if scoped else str(config['root'])
        grant = _approval(config)
        with _source({'transcript_path': path}, session, root, profile, scoped) as (stream, size, source, *_):
            # Submit follows the native start and context, before the user text.
            start = stream.tell()
            if size > start + _TAIL:
                stream.seek(size - _TAIL)
                stream.readline(_TAIL)
            started = context = False
            began = None
            while stream.tell() < size:
                line = stream.readline(size - stream.tell())
                if not line.endswith(b'\n'):
                    return
                if b'"task_started"' not in line and b'"turn_context"' not in line and not (
                        scoped and started and b'"event_msg"' in line and turn.encode() in line):
                    continue
                row = json.loads(line)
                data = row['payload']
                if row['type'] == 'event_msg' and data.get('type') == 'task_started':
                    attribution = data.get('turn_attribution') or {}
                    started = (_matches(data, session, turn) and not attribution.get('parent_turn_id')
                               and attribution.get('turn_id', turn) == turn
                               and attribution.get('root_turn_id', turn) == turn)
                    if started and scoped:
                        began, reason = desktop._start_details(row, data, desktop._approval_stamp(config),
                                                               session, turn, strict=True, priority_only=True)
                        if reason:
                            return
                    context = False
                elif (started and row['type'] == 'event_msg' and data.get('type') in desktop.ABORTED | {'task_complete'}
                      and _matches(data, session, turn)):
                    return
                elif started and row['type'] == 'turn_context':
                    context = _matches(data, session, turn) and data.get('cwd') == root
                    if not context:
                        return
            if started and context:
                ref = stamp, size, grant, _token(stream, source, grant, turn, size)
                if not scoped:
                    return ref
                # Waiting for a lock or receiving the same Submit again must
                # not give the verified turn another full lifetime.
                now = int(time.time() * 1000)
                age = max(0, now - began)
                tick = clock.now_ms() - age
                boot = clock.boot_id()
                if boot and tick < 0:
                    return  # A redelivered start predates this boot.
                return ref, dict(boot=boot, start=max(0, tick), wall=min(now, began) // 1000)
    except _INVALID:
        return None


def approved(config, ref, *, peer=False):
    """Recheck the live workspace. Only a scheduler reader can run inside a worker."""
    from scripts import learning, learning_scheduler_registry as registry

    try:
        current = learning.config_for(config.get('desktop_workspace', config['root']),
                                      trusted_internal=peer, _clock_only=True)
        return bool(current and timing.enabled(current) and current['state'] == config['state']
                    and _approval(current) == (ref[2] if ref else _approval(config)))
    except OSError as error:
        registry.enrollment_error(error)
        return False
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        if peer:
            raise registry.EnrollmentUnavailable from error
        return False
    except _INVALID:
        return False


_TABLE = """CREATE TABLE codex_open_rollouts (
    seq INTEGER PRIMARY KEY, stamp TEXT NOT NULL, position INTEGER NOT NULL, approval TEXT NOT NULL, token TEXT NOT NULL)"""
_TRIGGER = """CREATE TRIGGER codex_rollout_removed AFTER DELETE ON request_starts
    BEGIN DELETE FROM codex_open_rollouts WHERE seq=OLD.seq; END"""


def _compatible(db, *, create=False):
    """Skip an unknown extension without changing ordinary prompt or timing capture."""
    layout = dict(db.execute("SELECT name,sql FROM sqlite_master "
                             "WHERE name IN ('codex_open_rollouts','codex_rollout_removed')"))
    if not layout and create:
        db.execute(_TABLE)
        db.execute(_TRIGGER)
        return True
    return layout == {'codex_open_rollouts': _TABLE, 'codex_rollout_removed': _TRIGGER}


def remember(db, seq, ref):
    """An optional reference expires atomically with the existing live start."""
    if _compatible(db, create=True):
        db.execute('INSERT OR REPLACE INTO codex_open_rollouts VALUES(?,?,?,?,?)', (seq, *ref))


# A moved or voice-origin composer has no approved text at Submit. Keep its
# live reservation independent of messages and never count it as an attempt.
_SCOPED = """CREATE TABLE codex_scoped_starts (
    session TEXT NOT NULL, turn TEXT NOT NULL, stamp TEXT NOT NULL, position INTEGER NOT NULL,
    approval TEXT NOT NULL, token TEXT NOT NULL, boot TEXT, captured_ms INTEGER NOT NULL,
    resource TEXT, observed_at INTEGER NOT NULL, PRIMARY KEY (session, turn))"""


def _scoped(db, *, create=False):
    row = db.execute("SELECT sql FROM sqlite_master WHERE name='codex_scoped_starts'").fetchone()
    if row is None and create:
        db.execute(_SCOPED)
        return True
    return bool(row and row[0] == _SCOPED)


def _workspace_approval(grant, session, turn, relative):
    # Bind the workspace to this receipt without changing the existing table.
    digest = sha256(json.dumps([grant, session, turn, relative]).encode()).hexdigest()
    return f'{digest}:{relative}'


def _bound_workspace(config, grant, session, turn, approval):
    if not isinstance(approval, str):
        return
    _, _, relative = approval.partition(':')
    if not relative or '\x00' in relative or approval != _workspace_approval(grant, session, turn, relative):
        return  # An older reference proves only the parent, never the live workspace.
    path = Path(relative)
    if path.is_absolute() or '..' in path.parts or str(path) != relative:
        return
    return {**config, 'desktop_workspace': config['root'] / path}


def scoped_activity(db, config, event, provider):
    """Track only a live Submit or its matching Stop under the verified project grant."""
    from scripts.learning_priority import MAX_OPEN_SECONDS

    session, turn = event['session_id'], event.get('turn_id')
    if not isinstance(turn, str) or not desktop.UUID.fullmatch(turn):
        return
    if event['hook_event_name'] == 'Stop':
        if _scoped(db):
            db.execute('DELETE FROM codex_scoped_starts WHERE session=? AND turn=?', (session, turn))
        return
    if event['hook_event_name'] != 'UserPromptSubmit' or not timing.active(db) or not approved(config, None):
        return
    meta = {'timing': {'live': True}, 'rollout': event['transcript_path']}
    start = reference(config, session, turn, meta, scoped=True)
    if not start:
        return
    ref, anchor = start
    if not approved(config, ref) or not _fresh(anchor) or not _scoped(db, create=True):
        return
    stamp, position, grant, token = ref
    relative = Path(config.get('desktop_workspace', config['root'])).relative_to(config['root'])
    approval = _workspace_approval(grant, session, turn, str(relative))
    now = int(time.time())
    db.execute('DELETE FROM codex_scoped_starts WHERE observed_at<=?', (now - MAX_OPEN_SECONDS,))
    db.execute('INSERT OR IGNORE INTO codex_scoped_starts VALUES(?,?,?,?,?,?,?,?,?,?)',
               (session, turn, stamp, position, approval, token, anchor['boot'], anchor['start'],
                timing._tag('provider', provider), anchor['wall']))
    return True


def _fresh(item):
    from scripts.learning_priority import MAX_OPEN_SECONDS

    if not isinstance(item, dict):
        return False
    boot = clock.boot_id()
    if boot and item.get('boot'):
        start = clock.number(item.get('start'))
        return item['boot'] == boot and start is not None and 0 <= clock.now_ms() - start < MAX_OPEN_SECONDS * 1000
    wall = clock.number(item.get('wall'))
    return wall is not None and 0 <= int(time.time()) - wall < MAX_OPEN_SECONDS


def _pending(record):
    pending = record.get('codex_pending') if record else None
    if not isinstance(pending, dict):
        return {}
    return {k: v for k, v in pending.items() if _fresh(v)}


def pending_activity(config, event, provider):
    """Cover a lost Submit receipt in the existing private scheduler registration."""
    from scripts import learning_scheduler as scheduler, learning_scheduler_registry as registry

    session, turn = event['session_id'], event.get('turn_id')
    if (not isinstance(turn, str) or not desktop.UUID.fullmatch(turn)
            or not scheduler.policy(config) or not timing.enabled(config)):
        return
    scope = registry.scope(config)
    key = registry.key(scope)
    identity = f'{session}:{turn}'
    stop = event['hook_event_name'] == 'Stop'
    record = registry.read().get(key)
    if not record or (stop and identity not in _pending(record)):
        return
    if not stop:
        if not approved(config, None):
            return
        meta = {'timing': {'live': True}, 'rollout': event['transcript_path']}
        start = reference(config, session, turn, meta, scoped=True)
        if not start:
            return
        ref, anchor = start
    # A matching Stop is authoritative even when no terminal line follows.
    # Wait for the registry writer within the callback's existing deadline.
    with registry.edit() as records:
        record = records.get(key)
        if not record or record['state'] != scope['state']:
            return
        pending = _pending(record)
        if stop:
            pending.pop(identity, None)
        elif approved(config, ref) and _fresh(anchor):
            workspace = str(Path(event['cwd']).relative_to(config['root']))
            pending.setdefault(identity, dict(ref=list(ref), **anchor, provider=timing._tag('provider', provider),
                                              workspace=workspace))
        if pending:
            record['codex_pending'] = pending
        else:
            record.pop('codex_pending', None)


def _peer_approved(config, ref):
    """Recheck the exact workspace after each wait, including a receipt lookup."""
    from scripts import learning_scheduler_registry as registry

    workspace = config['desktop_workspace']
    try:
        if workspace.resolve(strict=True) != workspace or not stat.S_ISDIR(workspace.lstat().st_mode):
            return False
    except (FileNotFoundError, NotADirectoryError, ValueError, RuntimeError):
        return False
    with registry.checking_enrollment():
        return approved(config, ref, peer=True)


def pending_providers(db, record, config, *, dry_run):
    """Only retire matching references in the scheduler. Never edit another project's journal."""
    from scripts import learning_scheduler_registry as registry

    original = record.get('codex_pending') if record else None
    if not original or not isinstance(original, dict) or not timing._supported(db):
        return set()
    active = set()
    pending = _pending(record)
    for identity, item in list(pending.items()):
        db.check()
        try:
            session, turn = identity.split(':')
            stamp, position, grant, token = item['ref']
            relative = Path(item['workspace'])
            workspace = config['root'] / relative
            if (relative.is_absolute() or '..' in relative.parts or not desktop.UUID.fullmatch(session)
                    or not desktop.UUID.fullmatch(turn) or not _DATE.fullmatch(stamp) or not timing._opaque(token)
                    or not clock.number(position)):
                del pending[identity]
                continue
            selected = {**config, 'desktop_workspace': workspace}
        except _INVALID:
            del pending[identity]
            continue
        if not _peer_approved(selected, item['ref']):
            del pending[identity]
            continue
        # A duplicate Submit can take both paths. A direct Stop may have
        # committed before its rollout gets a terminal line. Check just
        # the indexed receipt for this exact turn, never the message text.
        closed = db.execute("""SELECT 1 FROM messages WHERE harness='codex' AND session=? AND turn=?
                               AND role IN ('assistant','abandoned')""", (session, turn)).fetchone()
        if closed or not _peer_approved(selected, item['ref']) or not _fresh(item):
            del pending[identity]
            continue
        try:
            result = _probe(config, grant, session, turn, stamp, position, token, not dry_run, scoped=True)
            if result is True:
                del pending[identity]
                continue
            if result:
                pending[identity] = {**item, 'ref': [stamp, result[0], grant, result[1]]}
        except _INVALID:
            pass  # An unavailable rollout cannot prove the request ended.
        if not _peer_approved(selected, item['ref']) or not _fresh(item):
            del pending[identity]
            continue
        active.add(timing._opaque(item.get('provider')))
    if not dry_run and pending != original:
        db.check()
        try:
            with registry.edit(blocking=False) as records:
                current = records.get(registry.key(record))
                if current and current['state'] == record['state'] and current.get('codex_pending') == original:
                    if pending:
                        current['codex_pending'] = pending
                    else:
                        current.pop('codex_pending', None)
        except OSError:
            pass  # Deferring cleanup cannot change the observed demand.
    return active


def scoped_starts(db):
    if not _scoped(db):
        return []
    return [((session, turn), *values) for session, turn, *values in db.execute(
        'SELECT session,turn,boot,captured_ms,resource,observed_at FROM codex_scoped_starts')]


def _scan(stream, size, session, turn):
    """Stop at a partial line. Only top-level terminal events count, including failures."""
    key = turn.encode()
    limit = min(size, stream.tell() + desktop.MAX_RECORD_BYTES)
    while stream.tell() < limit:
        before = stream.tell()
        line = stream.readline(min(desktop.MAX_RECORD_BYTES + 1, size - before))
        if not line.endswith(b'\n'):
            stream.seek(before)
            break
        if key not in line or b'"event_msg"' not in line:
            continue
        row = json.loads(line)
        data = row['payload']
        if (row['type'] == 'event_msg' and data.get('type') in desktop.ABORTED | {'task_complete'}
                and _matches(data, session, turn)):
            return True
    return False


def _probe(config, grant, session, turn, stamp, position, token, advance, *, scoped=False):
    if (not desktop.UUID.fullmatch(session) or not desktop.UUID.fullmatch(turn) or not _DATE.fullmatch(stamp)
            or type(position) is not int or position <= 0):
        return
    profile = _profile(config)
    event = {'transcript_path': _rollout(profile, stamp, session)}
    root = config.get('desktop_workspace', config['root']) if scoped else config['root']
    with _source(event, session, str(root), profile, scoped) as (stream, size, source, *_):
        if (position >= size or position < stream.tell()
                or token != _token(stream, source, grant, turn, position)):
            return
        if size - position > _TAIL:
            # Try the latest terminal first even on a long turn. Peer checks are
            # read-only and bounded. The owning timer also advances older gaps.
            stream.seek(size - _TAIL)
            stream.readline(_TAIL)
            if _scan(stream, size, session, turn):
                return True
            if not advance:
                return
            stream.seek(position)
        if _scan(stream, size, session, turn):
            return True
        end = stream.tell()
        if advance and end - position >= _TAIL:
            return end, _token(stream, source, grant, turn, end)


def ended(db, config, *, retire=False):
    """A peer can discount an exact terminal. Only the owning timer can persist a change."""
    rows = []
    if _scoped(db):
        rows.extend(((s, t), s, t, *data) for s, t, *data in db.execute(
            'SELECT session,turn,stamp,position,token,boot,approval FROM codex_scoped_starts'))
    if _compatible(db) and db.execute('SELECT 1 FROM codex_open_rollouts LIMIT 1').fetchone() and timing._supported(db):
        rows.extend(db.execute("""SELECT r.seq,m.session,m.turn,r.stamp,r.position,r.token,s.boot,r.approval
                                  FROM codex_open_rollouts r JOIN request_starts s ON s.seq=r.seq
                                  JOIN messages m ON m.seq=s.seq WHERE m.harness='codex' AND m.role='user'"""))
    if not rows:
        return set()
    try:
        grant = _approval(config)
    except _INVALID:
        return set()
    closed, progress, bindings = {}, {}, {}
    boot = clock.boot_id()
    for seq, session, turn, stamp, position, token, observed, approval in rows:
        if observed and boot and boot != observed:
            continue
        scoped = isinstance(seq, tuple)
        if not scoped and approval != grant:
            continue
        selected = _bound_workspace(config, grant, session, turn, approval) if scoped else config
        if selected is None:
            continue  # Keep the bounded hold until Stop or expiry. Do not consult the rollout.
        db.check()
        try:
            if _approval(config) != grant:
                return set()
        except _INVALID:
            continue
        if scoped:
            # The parent lookup can wait. Check the actual working directory last.
            ref = stamp, position, grant, token
            bindings[seq] = selected, ref, approval
            if not _peer_approved(selected, ref):
                closed[seq] = token
                continue
        try:
            result = _probe(selected, grant, session, turn, stamp, position, token, retire, scoped=scoped)
        except _INVALID:
            continue
        if result is True or (scoped and not _peer_approved(selected, ref)):
            closed[seq] = token
        elif result:
            progress[seq] = (*result, token)
    if not closed and not progress:
        return set()
    if retire:
        # A rollback-journal reader could otherwise delay COMMIT past the grant check.
        db.execute('BEGIN EXCLUSIVE')
    db.check()
    try:
        if _approval(config) != grant:
            return set()
    except _INVALID:
        return set()
    if retire:
        for seq, token in closed.items():
            if isinstance(seq, tuple):
                db.execute('DELETE FROM codex_scoped_starts WHERE session=? AND turn=? AND token=? AND approval=?',
                           (*seq, token, bindings[seq][2]))
                continue
            db.execute("""DELETE FROM request_starts WHERE seq=? AND EXISTS (
                          SELECT 1 FROM codex_open_rollouts WHERE seq=? AND token=?)""", (seq, seq, token))
        for seq, (position, updated, previous) in progress.items():
            if isinstance(seq, tuple):
                selected, ref, approval = bindings[seq]
                if _peer_approved(selected, ref):
                    db.execute('UPDATE codex_scoped_starts SET position=?,token=? '
                               'WHERE session=? AND turn=? AND token=? AND approval=?',
                               (position, updated, *seq, previous, approval))
                continue
            db.execute('UPDATE codex_open_rollouts SET position=?,token=? WHERE seq=? AND token=?',
                       (position, updated, seq, previous))
    return set(closed)
