"""An idle timer per enrolled journal. A sleeping timer never owns the worker lock."""
import fcntl
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from scripts.learning_automation import options


def policy(config):
    if (not config or not config.get('activity_v1') or not config.get('continuous_v1')
            or config.get('automation_needs_approval')):
        return None
    automation = config.get('automation') or {}
    settings = options(automation, 'scheduler')
    if automation.get('reflect') and settings['enabled']:
        return settings
    return None


def start(config):
    from scripts.learning import private_worker_file

    if not policy(config):
        return
    state = config['state']
    script = Path(__file__).with_name('learning.py').resolve()
    with private_worker_file(state / 'timer.lock') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        command = [sys.executable, '-B', str(script)]
        if config.get('task_profile'):
            command.extend(('--hermes-home', str(config['task_profile'])))
        command.extend(('idle-timer', str(config['root']), str(lock.fileno())))
        with private_worker_file(state / 'worker.log') as log:
            subprocess.Popen(command, cwd=config['root'], stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(lock.fileno(),))


def queued(db, config, *, now=None):
    from scripts.learning_after_turn import budget_available, ensure_schema
    from scripts.learning_activity import PREFIX

    ensure_schema(db)
    row = db.execute("SELECT status FROM after_turn_queue WHERE status!='done' AND (? OR instr(witness,?)=1) "
                     "ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END,id LIMIT 1",
                     (not config.get('task_profile'), PREFIX)).fetchone()
    return bool(row and (row[0] == 'running' or budget_available(db, now=now)))


def ready(db, config, *, now=None):
    from scripts.learning_batch import due, _utc
    from scripts.learning_replay import automatic_lesson

    automation = config['automation']
    settings = policy(config)
    if not settings:
        return False
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_batches'").fetchone() and db.execute(
            "SELECT 1 FROM learning_batches WHERE status='running' LIMIT 1").fetchone():
        return True
    if due(db, automation, now=now, include_catchup=settings['drain_queue']):
        return True
    if settings['drain_queue'] and queued(db, config, now=now):
        return True
    if not config.get('task_profile'):
        if automation.get('periodic_review'):
            from scripts.learning_periodic_schedule import active_batch
            deadline = db.execute('SELECT next_due_at FROM periodic_review_schedule WHERE id=1').fetchone()
            if active_batch(db) or not deadline or not deadline[0] or _utc(deadline[0]) <= _utc(now):
                return True
        if settings['drain_queue'] and automatic_lesson(config, db, now=now):
            return True
    return False


def _load(root, home):
    if home is None:
        from scripts.learning import config_for
        config = config_for(root, trusted_internal=True)
    else:
        from scripts.learning_profile import profile_context, profile_policy
        context = profile_context(root, home)
        config = context and profile_policy(context)
    if config and config['root'] == root and policy(config):
        return config
    return None


def arm(project, home):
    root = Path(project).resolve()
    if home is None:
        from scripts.learning import config_for
        config = config_for(root, trusted_internal=True)
    else:
        config = _load(root, home)
        if config:
            # Imports and profile-local task receipts have separate journals.
            shared = _load(root, None)
            if shared and (shared['state'] / 'journal.sqlite').is_file():
                start(shared)
    if config and (config['state'] / 'journal.sqlite').is_file():
        start(config)


def serve(root, home, descriptor):
    from scripts.learning import connection, wake

    def latest(db):
        return db.execute('SELECT COALESCE(MAX(seq),0) FROM messages').fetchone()[0]

    config = _load(root, home)
    if not config:
        return
    path = config['state'] / 'timer.lock'
    with os.fdopen(descriptor, 'a') as lock:
        if not os.path.samestat(path.lstat(), os.fstat(lock.fileno())):
            raise ValueError('Idle timer requires its private journal lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with connection(config) as db:
            cursor = latest(db)
        while True:
            time.sleep(60 * policy(config)['idle_minutes'])
            try:
                current = _load(root, home)
                if not current and home is None and (config['state'] / 'linked-pending.json').is_file():
                    from scripts.learning_experience_publish import wake_recovery
                    wake_recovery(root)
                if (not current or current['state'] != config['state'] or not Path(__file__).is_file()
                        or not path.exists() or not os.path.samestat(path.lstat(), os.fstat(lock.fileno()))):
                    return
                config = current
                with connection(config) as db:
                    last = latest(db)
                    pending = last == cursor and ready(db, config)
                    cursor = last
                if pending:
                    wake(config)
            except sqlite3.OperationalError:
                # A writer can span a tick. The durable queue remains authoritative.
                continue
