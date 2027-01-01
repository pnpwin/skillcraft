"""Bind a live Hermes example to its original auto-import approval, without mirroring its text."""
from collections import defaultdict
import json
from pathlib import Path
import sqlite3
import time

from scripts import learning, learning_profile, learning_scheduler_registry
from scripts.learning_automation import permits
from scripts.learning_followup import grant
from scripts.learning_followup_samples import (
    _exists, _reads, _request, _request_key, _turn, different_input, prior_prompt_sql, reserve,
)
from scripts.learning_journal import _digest
from scripts.learning_journal_hermes import _profile
from scripts.learning_scheduler import _journal_signature, timer_target
from scripts.learning_scheduler_registry import EnrollmentUnavailable, Inspection, InspectionStopped, WorkerInspection


def _permitted_profile(scope, shared=None):
    pair = scope and learning_profile.connected_policies(scope, clock_only=True)
    if not pair:
        return None
    current, local = pair
    identity = grant(current)
    if (not identity or (shared is not None and identity != grant(shared))
            or not local.get('continuous_v1') or not permits(local, 'comparison')):
        return None
    return {**local, **scope}


def _stamp(scope, shared=None):
    profile = _permitted_profile(scope, shared)
    return timer_target(profile) if profile else None


def session_metadata_allowed(config, profile):
    """Recheck the project grant before asking Hermes for the live session start."""
    try:
        # A first capture may still need to create its local journal.
        return bool(_permitted_profile(learning_profile.profile_context(config['root'], profile)))
    except (InspectionStopped, EnrollmentUnavailable, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return False


def remember(db, config, profile, key, seq, role, started):
    """The project message sequence alone cannot date a delayed import."""
    if not config.get('auto_import') or key[0] != 'hermes':
        return
    if role == 'user':
        if db.execute("SELECT 1 FROM messages WHERE harness='hermes' AND session=? AND seq<? LIMIT 1",
                      (key[1], seq)).fetchone():
            return
        stamp = _stamp(learning_profile.profile_context(config['root'], profile))
        if stamp:
            db.execute("""CREATE TABLE IF NOT EXISTS followup_starts (
                user_seq INTEGER PRIMARY KEY, stamp TEXT NOT NULL, received_ms INTEGER NOT NULL, started_ms INTEGER)""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS followup_start_removed AFTER DELETE ON messages BEGIN
                DELETE FROM followup_starts WHERE user_seq=OLD.seq; END""")
            db.execute("INSERT OR IGNORE INTO followup_starts(user_seq,stamp,received_ms) VALUES(?,?,?)",
                       (seq, stamp, time.time_ns() // 1_000_000))
    elif _exists(db, 'followup_starts'):
        db.execute("""UPDATE followup_starts SET started_ms=? WHERE user_seq=(
            SELECT user_seq FROM outcome_attempts WHERE answer_seq=?)""",
                   (started if type(started) is int and 0 < started < 2**63 else None, seq))


def mark_import(db, config):
    """An import may train on related feedback before a pending answer is reserved.

    Both import modes write feedback. Only automatic imports leave message
    stubs. Keep a single boundary, independent of message retention.
    """
    if (_exists(db, 'followup_publications') and (identity := grant(config))
            and db.execute("SELECT 1 FROM followup_publications WHERE grant_id=?", (identity,)).fetchone()):
        db.execute("""CREATE TABLE IF NOT EXISTS followup_last_import (
            id INTEGER PRIMARY KEY CHECK(id=1), through_seq INTEGER NOT NULL, imported_ms INTEGER NOT NULL)""")
        db.execute("""INSERT OR REPLACE INTO followup_last_import
                      SELECT 1,coalesce(max(seq),0),? FROM messages""", (time.time_ns() // 1_000_000,))


def sync(db, config, hermes, profile, session):
    """The only selection belongs to the project, in the same commit as its verified mirror."""
    if not session or not grant(config) or not _exists(hermes, 'followup_starts'):
        return
    try:
        scope = learning_profile.profile_context(config['root'], profile)
        stamp = _stamp(scope, config)
        if not stamp:
            return
        row = hermes.execute("""
            SELECT a.id,f.started_ms,f.received_ms FROM followup_starts f
            JOIN outcome_attempts a ON a.user_seq=f.user_seq JOIN messages m ON m.seq=f.user_seq
            WHERE m.harness='hermes' AND m.session=? AND f.stamp=?""", (session, stamp)).fetchone()
        if row and _stamp(scope, config) == stamp:
            reserve(db, config, row['id'], row['started_ms'], original=hermes, profile_stamp=stamp,
                    received_ms=row['received_ms'])
    except (InspectionStopped, EnrollmentUnavailable, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return


def _location(config, owner):
    # A strict project has a binding even when profile-local Reflect is off.
    # Do not open unrelated profile directories or persist another path.
    for state in learning_scheduler_registry.project_states(config):
        if _digest(state) == owner:
            return Path(state).parents[2]
    if config['scope'] == 'home':
        settings = config['automation']['harnesses'].get('hermes', {})
        for path in (config.get('hermes_skill_home'), settings.get('home'), Path.home() / '.hermes'):
            if path and _digest(str(learning.learning_state(config['root'], Path(path)))) == owner:
                return Path(path)
    return None


def _scope(config, owner):
    profile = owner and _location(config, owner)
    scope = profile and learning_profile.profile_context(config['root'], profile)
    return scope if scope and _digest(str(scope['state'])) == owner else None


def _checked_source(db, original, scope, config, stamp):
    """Keep every participating profile bound through the shared decision."""
    path = scope['state'] / 'journal.sqlite'
    signature = _journal_signature(path)

    def approved():
        return (_stamp(scope, config) == stamp and learning_profile.same_profile(
            scope, learning_profile.profile_context(config['root'], scope['task_profile']))
            and _journal_signature(path) == signature)

    if isinstance(db, WorkerInspection):
        db.require_at_commit(approved)
    return Inspection(original, approved)


def independent_of_mirrors(db, config, sample, prompt):
    """Include evidence-only imports. A missing sequence cannot establish that work was later."""
    request_key = _request_key(prompt)
    # A later auto-import can add message sequences to an earlier manual
    # receipt. Treat earlier insertions as a reason to check for duplicates
    # as well. Never persist a rowid or use it to authorize a comparison.
    earlier = defaultdict(list)
    for attempt, profile_id, owner in db.execute("""
        SELECT a.id,t.profile_id,m.owner FROM outcome_attempts a
        JOIN outcome_tasks t ON t.id=a.task LEFT JOIN outcome_mirrors m USING(scope_id,profile_id)
        WHERE a.origin='hermes_mirror'
          AND (a.user_seq IS NULL OR a.user_seq<? OR a.rowid<(SELECT rowid FROM outcome_attempts WHERE id=?))""",
            (sample['user_seq'], sample['attempt'])):
        earlier[profile_id, owner].append(attempt)
    for (profile_id, owner), attempts in earlier.items():
        scope = _scope(config, owner)
        stamp = _stamp(scope, config)
        if not stamp:
            return False
        with learning_profile.profile_database(scope, scan_only=True) as original:
            source = _checked_source(db, original, scope, config, stamp)
            original.execute('BEGIN')
            if _profile(source) != profile_id:
                return False
            # A restored journal can keep its identity while losing recent
            # attempts. Compare only the imported receipts and require all of them.
            found = 0
            text, joins = prior_prompt_sql(source)
            for key, earlier in source.execute(f"""
                SELECT u.case_key,{text} FROM outcome_attempts a
                JOIN messages u ON u.seq=a.user_seq JOIN messages v ON v.seq=a.answer_seq
                {joins}
                WHERE a.id IN (SELECT value FROM json_each(?)) AND a.origin='live' AND a.state='completed'
                  AND u.harness='hermes' AND v.harness=u.harness AND u.role='user' AND v.role='assistant'
                  AND u.session=v.session AND u.turn=v.turn""", (json.dumps(attempts),)):
                if key == sample['prompt_key'] and not different_input(prompt, earlier, key):
                    return False
                if earlier and _request_key(earlier) == request_key:
                    return False
                found += 1
            if found != len(attempts):
                return False
            source.check()
    return True


def mirrored_prompts(db, config, records, checks, collisions):
    """Read only the selected inputs in each still-approved profile. Never fill shared stubs."""
    profiles = defaultdict(dict)
    for row in records:
        if row['harness'] == 'hermes':
            profiles[row['profile_id'], row['owner'], row['profile_stamp']][row['attempt']] = row
    prompts = {}
    for (profile, owner, stamp), attempts in profiles.items():
        scope = _scope(config, owner)
        if not stamp or _stamp(scope, config) != stamp:
            return {}
        with learning_profile.profile_database(scope, scan_only=True) as original:
            source = _checked_source(db, original, scope, config, stamp)
            original.execute('BEGIN')
            if _profile(source) != profile:
                return {}
            for attempt, prompt, answer, case_key, confirmed in source.execute("""
                    SELECT a.id,u.excerpt,v.excerpt,u.case_key,u.excerpt=o.prompt AND v.excerpt=o.answer
                    FROM outcome_attempts a
                    JOIN messages u ON u.seq=a.user_seq JOIN messages v ON v.seq=a.answer_seq
                    LEFT JOIN observed_turns o ON o.harness=u.harness AND o.session=u.session AND o.turn=u.turn
                    WHERE a.id IN (SELECT value FROM json_each(?)) AND a.origin='live' AND a.state='completed'
                      AND u.harness='hermes' AND v.harness=u.harness AND u.role='user' AND v.role='assistant'
                      AND u.session=v.session AND u.turn=v.turn""", (json.dumps(list(attempts)),)):
                row = attempts[attempt]
                if row['prompt_key'] in collisions and (not confirmed or case_key != row['prompt_key']):
                    return {}
                if prompt and answer and _digest(prompt, answer) == row['dialogue_hash']:
                    prompts[attempt] = prompt
            source.check()
            checks.append(source.check)
    return prompts


def _original_scope(db, config, sample):
    mirror = _turn(db, sample['attempt'])
    if not mirror or mirror['origin'] != 'hermes_mirror':
        return None
    owner = db.execute("SELECT owner FROM outcome_mirrors WHERE scope_id=? AND profile_id=?",
                       (mirror['scope_id'], mirror['profile_id'])).fetchone()
    scope = owner and _scope(config, owner[0])
    if not scope or _stamp(scope, config) != sample['profile_stamp']:
        return None
    return scope, mirror


def comparison_profile(db, config, sample):
    """A strict comparison needs the shared grant and the original profile's route."""
    origin = _original_scope(db, config, sample)
    if not origin:
        return None
    scope, _ = origin
    pair = learning_profile.connected_policies(scope)
    if not pair or grant(pair[0]) != grant(config) or not permits(pair[1], 'comparison'):
        return None
    local = pair[1]
    return {**config, **scope, 'hermes': True, 'hermes_skill_home': scope['task_profile'],
            'profile_harnesses': local['automation']['harnesses'], 'profile_skills': local['skills']}


def original_request(db, config, sample, held):
    origin = _original_scope(db, config, sample)
    if not origin:
        return None
    scope, mirror = origin
    with learning_profile.profile_database(scope, scan_only=True) as original:
        original.row_factory = sqlite3.Row
        source = _checked_source(db, original, scope, config, sample['profile_stamp'])
        original.execute('BEGIN')
        row = _turn(source, sample['attempt'])
        if (not row or _profile(source) != mirror['profile_id'] or row['task'] != mirror['task']
                or _reads(db, sample['attempt']) != _reads(source, sample['attempt'])
                or not source.execute("""SELECT 1 FROM followup_starts
                                        WHERE user_seq=? AND stamp=? AND started_ms=?""",
                                      (row['user_seq'], sample['profile_stamp'], sample['started_ms'])).fetchone()):
            return None
        text = _request(source, config, sample, row, held)
        source.check()
        return text
