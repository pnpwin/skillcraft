"""Prospective comparisons. Only a scheduled worker can open a sampling window."""
import re
import sqlite3
import stat
import time

from scripts import learning
from scripts.inputs import checking_inputs
from scripts.learning_automation import FOLLOWUP_LIMITS, automation_approval, permits
from scripts.learning_journal import _digest
from scripts.learning_journal_schema import enabled, installed
from scripts.learning_publications import list_pending_publications
from scripts.learning_scheduler_registry import EnrollmentUnavailable, InspectionStopped, WorkerInspection


def grant(config):
    """Neither an old strict policy nor approval of the ordinary judge opts in."""
    from scripts.learning_batch import _scope_hash

    policy = (config or {}).get('automation') or {}
    if (policy.get('followup_comparisons') is not True or not policy.get('reflect')
            or config.get('automation_needs_approval') or not config.get('continuous_v1')
            or not enabled(config) or config.get('hermes') or config.get('task_profile')
            or not permits(config, 'background') or not permits(config, 'comparison')
            or config.get('learning_permissions', {}).get('comparison') is not True
            or (config.get('automation_inputs') or {}).get('followup_comparisons') != FOLLOWUP_LIMITS):
        return None
    token = config.get('followup_grant')
    if not isinstance(token, str) or not re.fullmatch('[a-f0-9]{32}', token):
        return None
    return _digest(token, _scope_hash(config), config['scope'], str(config['root']), str(config['state']),
                   config.get('_project_identity'))


def status(db, config):
    """Last scheduled observation, never authority to dispatch."""
    identity = grant(config)
    result = {'enabled': bool(identity), 'publications': 0, 'status': 'disabled'}
    if not identity:
        return result
    from scripts.learning_followup_samples import counts
    from scripts import learning_followup_results

    def active():
        try:
            return dict(active_publications(config, getattr(db, 'check', lambda: None)))
        except (OSError, ValueError, TypeError, KeyError):
            return {}

    result.update(counts(db, identity))
    result.update(learning_followup_results.status(db, identity, active, config))
    result.update(FOLLOWUP_LIMITS, status='awaiting_publication')
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='followup_publications'").fetchone():
        count = db.execute('SELECT count(*) FROM followup_publications WHERE grant_id=?', (identity,)).fetchone()[0]
        if count:
            result.update(status='observed', publications=count)
    return result


def active_publications(config, recheck, *, observe=None):
    """Reuse the recorded snapshots. Do not recover or create archives here."""
    targets = {}
    for name, settings in config['skills'].items():
        if name in config.get('excluded_skills', ()) or 'linked_target' in settings:
            continue
        recheck()
        target = learning.skill_source(config, settings)
        if (target / 'SKILL.md').is_file():
            targets[str(target)] = name
    groups = list_pending_publications(config['state'], verified_targets=targets, recheck=recheck, observe=observe)
    for group in groups:
        event = group['events'][-1]
        yield _digest(group['target']), event


def _save(db, reader, identity, events):
    reader.begin_immediate()
    try:
        reader.execute("""CREATE TABLE IF NOT EXISTS followup_publications (
            source_id TEXT PRIMARY KEY, version TEXT NOT NULL, previous_version TEXT,
            publication_id TEXT NOT NULL, grant_id TEXT NOT NULL,
            opened_ms INTEGER NOT NULL, after_seq INTEGER NOT NULL)""")
        # Exclude every prior user message, including turns still in progress.
        after = reader.execute("SELECT coalesce(max(seq),0) FROM messages").fetchone()[0]
        opened = time.time_ns() // 1_000_000
        previous = {row[0]: tuple(row[1:]) for row in reader.execute(
            "SELECT source_id,version,previous_version,publication_id,grant_id FROM followup_publications")}
        for source in previous.keys() - events.keys():
            reader.execute("DELETE FROM followup_publications WHERE source_id=?", (source,))
        for source, event in events.items():
            lineage = (event['after_hash'], event['before_hash'], _digest(event['event_id']), identity)
            if previous.get(source) != lineage:
                reader.execute("INSERT OR REPLACE INTO followup_publications VALUES(?,?,?,?,?,?,?)",
                               (source, *lineage, opened, after))
        reader.commit()
    finally:
        if db.in_transaction:
            db.rollback()


def refresh(config, db, *, reload_config, compare=False):
    """A promotion's timestamp can precede its exchange. Observe the installed result instead."""
    identity = grant(config)
    if not identity or not installed(db):
        return {'status': 'disabled'}
    if db.in_transaction:
        return {'status': 'deferred'}

    def approved():
        return identity == grant(learning.config_for(config['root'], trusted_internal=True, _clock_only=True))

    reader = WorkerInspection(db, approved)
    stamps = {}

    def stamp(path):
        info = path.lstat()
        return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def observe(path):
        # Track the inputs before hashing. Directory stamps cover new or
        # removed members. Never reread whole packages under a journal lock.
        reader.check()
        first = stamps.setdefault(path, stamp(path))
        if stat.S_ISDIR(first[2]):
            for item in path.rglob('*'):
                stamps.setdefault(item, stamp(item))

    def unchanged():
        return all(stamp(path) == old for path, old in stamps.items()) and approved()

    try:
        reader.check()
        current = reload_config()
        if grant(current) != identity:
            raise InspectionStopped
        with checking_inputs(reader.check):
            if (automation_approval(current, recheck=reader.check) != current['automation_inputs']
                    or not learning.approval_still_current(current, learning.require_model_approval(current),
                                                           recheck=reader.check)):
                raise InspectionStopped
            events = dict(active_publications(current, reader.check, observe=observe))
        reader.require_at_commit(unchanged)
        _save(db, reader, identity, events)
        if events:
            from scripts.learning_followup_samples import prepare
            with checking_inputs(reader.check):
                if not prepare(db, approved, current, identity, unchanged):
                    return {'status': 'deferred'}
        if compare:
            from scripts.learning_followup_replay import run_pending
            outcome = run_pending(current, db, events, approved=approved, unchanged=unchanged,
                                  reload_config=reload_config)
            return {**status(reader, current), 'dispatch': outcome}
        return status(reader, current)
    except (InspectionStopped, EnrollmentUnavailable, OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return {'status': 'unavailable'}
