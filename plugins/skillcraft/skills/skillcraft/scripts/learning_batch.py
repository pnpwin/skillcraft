"""Persisted, due-driven orchestration for automatic Learning candidates.

Model work is delegated to an injected callback so the scheduler never receives
raw sessions, configuration secrets, or holdout contents by itself.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import re
import time
import sqlite3
import shutil
import tempfile
from hashlib import sha256

from scripts.learning_defaults import V1_MAX_CANDIDATES_PER_BATCH, candidate_limit
from scripts.learning_promotion import write_recovery_record
from scripts.utils import read_json, tree_hash


def _file_hash(path):
    digest = sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _skill_id(topic):
    value = re.sub(r"[^A-Za-z0-9_-]+", "-", topic.strip()).strip("-_")[:64]
    if not value or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        return ""
    return value


SCHEMA = """
CREATE TABLE IF NOT EXISTS learning_automation_schedule (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_due_at TEXT,
    last_started_at TEXT,
    last_completed_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS learning_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    report TEXT NOT NULL DEFAULT '{}',
    manual_topic TEXT,
    after_turn_id INTEGER,
    schedule_kind TEXT
);
CREATE TABLE IF NOT EXISTS learning_batch_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES learning_batches(id),
    ordinal INTEGER NOT NULL,
    operation TEXT NOT NULL,
    name TEXT NOT NULL,
    topic TEXT NOT NULL,
    source_table TEXT NOT NULL,
    row_ids TEXT NOT NULL,
    scope_hash TEXT NOT NULL DEFAULT '',
    requires_continuous INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    result TEXT,
    error TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(batch_id, operation, name, topic)
);
"""

ELIGIBLE_KINDS = {"success", "failure", "correction"}
MAX_CATCHUP_BATCHES = 2


def _utc(value=None):
    if value is None:
        value = datetime.now(timezone.utc)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        value = parsed
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _stamp(value=None):
    return _utc(value).isoformat(timespec="seconds").replace("+00:00", "Z")


def _ensure_schema(db):
    from scripts.learning_scheduler_registry import inspected_schema_current

    if inspected_schema_current(db, SCHEMA):
        return
    for statement in SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)
    columns = {row[1] for row in db.execute("PRAGMA table_info(learning_batch_items)")}
    if "scope_hash" not in columns:
        db.execute("ALTER TABLE learning_batch_items ADD COLUMN scope_hash TEXT NOT NULL DEFAULT ''")
    if 'requires_continuous' not in columns:
        db.execute('ALTER TABLE learning_batch_items ADD COLUMN requires_continuous INTEGER NOT NULL DEFAULT 0')
    if 'manual_topic' not in {row[1] for row in db.execute('PRAGMA table_info(learning_batches)')}:
        db.execute('ALTER TABLE learning_batches ADD COLUMN manual_topic TEXT')
    if 'after_turn_id' not in {row[1] for row in db.execute('PRAGMA table_info(learning_batches)')}:
        db.execute('ALTER TABLE learning_batches ADD COLUMN after_turn_id INTEGER')
    if 'schedule_kind' not in {row[1] for row in db.execute('PRAGMA table_info(learning_batches)')}:
        db.execute('ALTER TABLE learning_batches ADD COLUMN schedule_kind TEXT')


def _ordinary_reflect(automation):
    return (automation.get('reflect') is True and automation.get('ab_before_apply') is False
            and any(automation.get(key) is True for key in ('create', 'improve')))


def _pair_ready(db, automation):
    return (_ordinary_reflect(automation) and _table_exists(db, 'task_wakes')
            and db.execute("SELECT 1 FROM task_wakes WHERE ready=1 LIMIT 1").fetchone() is not None)


def _catchup_remaining(db, automation, now=None):
    if (not _ordinary_reflect(automation) or automation.get('interval_days', 7) != 1
            or not _table_exists(db, 'learning_batches')
            or 'schedule_kind' not in {row[1] for row in db.execute('PRAGMA table_info(learning_batches)')}):
        return 0
    regular = db.execute("SELECT id,created_at,status,report FROM learning_batches "
                         "WHERE schedule_kind='scheduled' ORDER BY id DESC LIMIT 1").fetchone()
    if regular is None or _utc(regular['created_at']) + timedelta(days=1) <= _utc(now):
        return 0
    if db.execute("SELECT 1 FROM learning_batches WHERE status='running' AND manual_topic IS NOT NULL LIMIT 1").fetchone():
        # A catch-up pass must leave an interrupted focused review resumable.
        return 0
    passes = db.execute("SELECT status,report FROM learning_batches WHERE id>? AND schedule_kind='catchup' "
                        "ORDER BY id", (regular['id'],)).fetchall()
    cap = candidate_limit(automation)
    if any(row['status'] not in {'done', 'blocked', 'awaiting_checks'}
           or json.loads(row['report']).get('candidate_count', 0) < cap for row in (regular, *passes)):
        return 0
    return max(0, MAX_CATCHUP_BATCHES - len(passes))


def paused_opencode(db):
    """Keep waiting batches resumable without letting them monopolize a journal."""
    from scripts.scheduler_opencode import snapshot_ready

    if not {'report', 'after_turn_id'} <= {row[1] for row in db.execute('PRAGMA table_info(learning_batches)')}:
        return {}
    paused = dict(db.execute(
        "SELECT id,after_turn_id FROM learning_batches WHERE status='running' AND json_valid(report) "
        "AND json_extract(report,'$.status')='opencode_unavailable'"))
    return paused if paused and not snapshot_ready() else {}


def due(db, automation, *, now=None, include_tasks=True, include_catchup=False, paused=None):
    """Return whether automatic work is due, persisting its next-run time."""
    _ensure_schema(db)
    if not isinstance(automation, dict) or not any(automation.get(key) is True for key in ("create", "improve")):
        return False
    current = _utc(now)
    row = db.execute("SELECT * FROM learning_automation_schedule WHERE id=1").fetchone()
    if row is None:
        db.execute(
            "INSERT INTO learning_automation_schedule(id,next_due_at,updated_at) VALUES(1,?,?)",
            (_stamp(current), _stamp(current)),
        )
        return True
    # An interrupted batch is resumable immediately, regardless of interval.
    running = db.execute("SELECT id FROM learning_batches WHERE status='running' AND manual_topic IS NULL").fetchall()
    if running and paused is None:
        paused = paused_opencode(db)
    if any(batch[0] not in paused for batch in running):
        return True
    next_due, last_started = row[1], row[2]
    if last_started:
        configured_due = _stamp(_utc(last_started) + timedelta(days=automation.get('interval_days', 7)))
        if configured_due != next_due:
            db.execute('UPDATE learning_automation_schedule SET next_due_at=?,updated_at=? WHERE id=1',
                       (configured_due, _stamp(current)))
            next_due = configured_due
    if not next_due or _utc(next_due) <= current:
        return True
    return bool((include_tasks and _pair_ready(db, automation))
                or (include_catchup and _catchup_remaining(db, automation, now=current)))


def batch_status(config, db, *, now=None):
    """Return durable batches, the schedule and ordinary Reflect coverage without writing."""
    batch = (db.execute("SELECT * FROM learning_batches ORDER BY id DESC LIMIT 1").fetchone()
             if _table_exists(db, 'learning_batches') else None)
    schedule = (db.execute("SELECT * FROM learning_automation_schedule WHERE id=1").fetchone()
                if _table_exists(db, 'learning_automation_schedule') else None)
    policy = config['automation']
    interval = policy.get('interval_days', 7)
    if schedule is not None:
        schedule = dict(schedule)
        if schedule['last_started_at']:
            schedule['next_due_at'] = _stamp(_utc(schedule['last_started_at']) + timedelta(days=interval))
    report = json.loads(batch["report"]) if batch else None
    topics = []
    if config['automation'].get('reflect') and _table_exists(db, 'observations'):
        from scripts.learning_reflection import plan

        lessons = {row['id']: row['topic'] for row in db.execute(
            'SELECT id, topic FROM learning_lessons')} if _table_exists(db, 'learning_lessons') else {}
        topics = sorted({lessons.get(item['topic'], item['topic']) for item in plan(db, config, [], initialize=False)})
    result = {
        "batch": dict(batch) if batch else None,
        "report": report,
        "schedule": schedule,
        "reflection_topics": topics,
        "pending_items": db.execute(
            "SELECT COUNT(*) FROM learning_batch_items WHERE status IN ('pending','running') "
            "OR result LIKE '%\"status\": \"awaiting_checks\"%'"
        ).fetchone()[0] if _table_exists(db, 'learning_batch_items') else 0,
        "resources": (report or {}).get("resources") if report else None,
        "resource_report_html": (report or {}).get("resource_report_html") if report else None,
    }
    if _ordinary_reflect(policy):
        from scripts.learning_tasks import plan as task_plan

        started = schedule['last_started_at'] if schedule else None
        defer_since = started if interval == 1 and started and _utc(now) < _utc(schedule['next_due_at']) else None
        result['reflect_queue'] = {
            **task_plan(db, config, recent_first=False, queue_view=True, scope_hash=_scope_hash(config),
                        defer_since=defer_since),
            'interval_days': interval,
            'catchup_batches_available': _catchup_remaining(db, policy, now=now),
        }
    try:
        from scripts.learning_after_turn import status as after_turn_status
        result['after_turn'] = after_turn_status(db, now=now)
        result['continuous_learning_approved'] = bool(config.get('continuous_v1'))
    except sqlite3.Error:
        result['after_turn'] = None
    return result


def approved_catalog_probe(config, harnesses, skill_name):
    from scripts.learning_candidates import native_catalog_probe
    from scripts.learning_worker import approved_runner, runner_environment
    from scripts.scheduler_opencode import require_runner

    if config.get('task_profile') is None:
        require_runner(harnesses)

    def catalog_probe(target_path, *, harness):
        probes = []
        target_hash = tree_hash(target_path)
        profile = config.get('task_profile')
        runners = {'hermes': {'home': str(profile)}} if profile is not None else harnesses
        for name, settings in runners.items():
            context = (runner_environment(name, settings) if profile is not None
                       else approved_runner(config, name, settings, skill_name=skill_name))
            with context:
                models = {} if profile is not None else {name: settings['model']}
                probe = native_catalog_probe(config['root'], name, models)
                evidence = probe(target_path, harness=name)
            if (evidence.get('path') != str(Path(target_path).resolve()) or evidence.get('hash') != target_hash
                    or evidence.get('enabled') is False):
                raise ValueError('Native catalog did not confirm the exact candidate path and hash')
            probes.append(evidence)
        return {'harness': harness, 'path': str(Path(target_path).resolve()),
                'hash': target_hash, 'native_probes': probes}

    return catalog_probe


def publish_creation(config, candidate, harnesses, collision_roots, *, basic_review=None,
                     promotion_guard=None, origin=None, review_evidence=(), new_script_review=False,
                     experience_db=None, route_consent=None, route_confirmation=None, publication_check=None,
                     confirm_revision=None):
    from scripts.learning import learning_state
    from scripts.learning_automation import automation_approval
    from scripts.learning_candidates import _candidate_dir, apply_candidate
    from scripts.learning_publications import lesson_origin
    from scripts.learning_worker import (EDITABLE, SCHEDULED_EDITABLE, judge_revision,
                                         selected_files, verify_revision_receipt)

    from scripts.learning_profile import confirmation_lock, reload_policy, require_publication_policy

    current = reload_policy(config)
    policy = (current or {}).get('automation') or {}
    if (not current or current['fingerprint'] != config['fingerprint']
            or not policy.get('auto_apply') or not harnesses
            or current.get('automation_inputs') != config.get('automation_inputs')
            or automation_approval(current) != current.get('automation_inputs')):
        raise ValueError('Owner approval changed before automatic application')
    if candidate.get('lesson'):
        from scripts.learning_reflection import approved_cases
        operation = 'improve' if candidate['kind'] == 'revision' else 'create'
        if not current['automation'].get('reflect') or not current['automation'].get(operation):
            raise ValueError('Reflection publication is no longer approved')
        if basic_review is None:
            approved_cases(current, candidate['name'], candidate)
    if basic_review is not None and (not candidate.get('lesson') or policy.get('ab_before_apply') is not False):
        raise ValueError('Publication without A/B is outside the approved policy')
    if origin == 'periodic' and (not policy.get('improve')
                                 or (policy.get('periodic_review') or {}).get('mode') != 'improve'):
        raise ValueError('Periodic publication is outside the approved policy')
    approval = {'basic_review': basic_review} if basic_review is not None else {}
    if confirm_revision is not None:
        approval['confirm_revision'] = confirm_revision
    approval['origin'] = origin or (
        lesson_origin(basic=basic_review is not None) if candidate.get('lesson') else 'scheduled')
    experience = (candidate.get('lesson') or {}).get('experience_hypothesis') is True
    repair = (candidate.get('lesson') or {}).get('problem')
    if (experience or repair) and experience_db is None:
        raise ValueError('Publication requires the current evidence journal')
    if experience or (repair and promotion_guard is None):

        @contextmanager
        def lock_experience_evidence():
            experience_db.commit()
            experience_db.execute('BEGIN IMMEDIATE')
            try:
                if repair:
                    from scripts.learning_repairs import require_before_write

                    require_before_write(experience_db, config, repair, candidate)
                yield
            except BaseException:
                experience_db.rollback()
                raise
            else:
                experience_db.commit()

        promotion_guard = lock_experience_evidence
    if experience:
        from scripts.learning_experience_publish import receipt

        approval['experience_review'] = lambda record: receipt(config, record, harnesses, experience_db)
        approval['origin'] = 'reflect'
    skill_name = candidate['name'] if origin == 'periodic' or candidate.get('lesson') else None

    def review_revision(source, snapshot, record, receipt):
        latest = reload_policy(config)
        if (not latest or latest['fingerprint'] != current['fingerprint']
                or latest.get('automation_inputs') != current.get('automation_inputs')
                or automation_approval(latest) != latest.get('automation_inputs')):
            raise ValueError('Owner approval changed during automatic revision review')
        settings = latest['skills'].get(record['name'])
        if not settings:
            raise ValueError('The skill is no longer enrolled for automatic revision')
        stamp = {'metadata_stamp': record.get('metadata_stamp'),
                 'intended_skill_mode': record['candidate_modes_map']['SKILL.md']}
        if receipt is not None:
            verify_revision_receipt(latest, settings, source, snapshot, receipt, scheduled=True, **stamp)
            # For a completed swap the caller checks the backup, not a pending write.
            # Only refresh a valid older approval while the original is still live.
            if receipt.get('text_only') is True or source != Path(record['source_path']):
                return receipt
        reviews = _candidate_dir(config['state'], record['id']) / 'revision-reviews'
        if reviews.is_symlink():
            raise ValueError('Revision review artifacts cannot be written through a symlink')
        reviews.mkdir(mode=0o700, exist_ok=True)
        parent = Path(tempfile.mkdtemp(prefix='attempt-', dir=reviews))
        limits = ['SKILL.md'] if record.get('lesson') else SCHEDULED_EDITABLE
        from scripts.learning_experience import holdout_resource_guard

        supplied = selected_files(source, settings.get('editable', EDITABLE), (), limits=limits,
                                  protected=holdout_resource_guard(latest))
        lesson = record.get('lesson') or {}
        evidence = [*review_evidence, *(lesson[key] for key in ('reason', 'applies_when', 'rule')
                                        if isinstance(lesson.get(key), str))]
        receipt = judge_revision(latest, record['name'], settings, harnesses, source, snapshot,
                                 parent / 'review', scheduled=True, supplied_paths=supplied, evidence=evidence,
                                 text_only=True, **stamp)
        verify_revision_receipt(latest, settings, source, snapshot, receipt, scheduled=True, **stamp)
        return receipt

    if (candidate.get('lesson') or {}).get('home_inference'):
        if (route_consent is None or route_confirmation is None or config.get('task_profile') is not None
                or config.get('scope') != 'home'):
            raise ValueError('Inferred publication requires both original enrollment checks')
        write_consent = route_consent
        approval['confirmation_guard'] = route_confirmation
    else:
        write_consent = require_publication_policy(config)
        approval['confirmation_guard'] = lambda: confirmation_lock(config)
    if repair:
        from scripts.learning_repairs import confirmation_guard

        approval['confirmation_guard'] = confirmation_guard(
            experience_db, config, candidate, approval['confirmation_guard'])
    if publication_check is not None or repair:
        original_check = write_consent

        def write_consent(record):
            if original_check:
                original_check(record)
            if publication_check is not None:
                publication_check(record)
            if repair:
                from scripts.learning_repairs import require_before_write

                require_before_write(experience_db, config, repair, record)

    confirmed = confirm_revision is not None and (candidate.get('catalog') or {}).get('verified') is True
    return apply_candidate(candidate_id=candidate['id'], state_dir=config['state'],
                           project_root=config['root'], collision_roots=collision_roots,
                           catalog_probe=None if confirmed else approved_catalog_probe(config, harnesses, skill_name),
                           harness='hermes' if config.get('task_profile') is not None else next(iter(harnesses)),
                           promotion_guard=promotion_guard, revision_review=review_revision,
                           new_script_review=new_script_review,
                           write_consent=write_consent,
                           publication_state=learning_state(config['root']), **approval)


def resume_verified_creation(candidate, attempt, cases, harness, model, settings, models):
    """Reuse the exact completed evaluation when publication was interrupted."""
    from scripts.learning_candidates import _trusted_pass

    saved = candidate.get("verification") or {}
    if saved.get("trusted_pass") is not True:
        return None
    try:
        workspace = Path(saved["workspace"]).resolve(strict=True)
        report_path = workspace / "benchmark.json"
        review_path = workspace / "review.html"
        if (not workspace.is_relative_to(attempt.resolve()) or
                str(report_path) != saved["report"] or str(review_path) != saved["review"] or
                not review_path.is_file() or _file_hash(report_path) != saved["report_hash"] or
                saved.get("candidate_hash") != candidate["candidate_hash"]):
            return None
        report = read_json(report_path)
        metadata = report["metadata"]
        if (metadata.get("harness") != harness or metadata.get("model") != model
                or metadata.get("judge_model") != models.get("judge_model")
                or metadata.get("repeats") != settings.get("repeats", 3)
                or metadata.get("timeout_seconds") != settings.get("timeout", 180)
                or metadata.get("evals") != cases):
            return None
        passed, reason, proof = _trusted_pass(report, candidate["candidate_eval_hash"],
                                              candidate.get("source_hash"), candidate.get("source_eval_hash"), workspace)
        if not passed or proof != saved["quality_evidence"]:
            return None
        return {"candidate": candidate, "report": report, "trusted_pass": True, "reason": reason}
    except (KeyError, OSError, TypeError, ValueError, RuntimeError):
        return None


def create_candidate(config, db, name, settings, observations, batch_id, *, staged_id=None):
    """Keep the entire qualification, including the trigger checks, behind one replay decision."""
    from scripts.learning_dispatch import Deferred, validation_unissued

    identity = _json([config.get("fingerprint"), name, _row_ids(observations)])
    candidate_id = staged_id or f"auto-{batch_id}-{sha256(identity.encode()).hexdigest()[:16]}"
    attempt = Path(config["state"]) / "batches" / str(batch_id) / name
    try:
        return _create_candidate(config, db, name, settings, observations, batch_id, attempt, candidate_id, staged_id)
    except Deferred as pause:
        if pause.reason != 'opencode_unavailable':
            raise
        checks = list(attempt.glob('verification-*'))
        if not checks or (not pause.previous_attempts and all(map(validation_unissued, checks))):
            raise
        return {'status': 'awaiting_checks', 'ab': 'incomplete', 'candidate_id': candidate_id,
                'workspace': str(attempt), 'reason': 'OpenCode became unavailable after A/B started. '
                'Review the saved draft and results before publication.'}


_PROMPT_EXCERPT = 700
_CONFIRMATION_EXCERPT = 500


def _creation_training_inputs(name, topic, observations, train):
    """Only observations mapped to a training case can inform the author."""
    from scripts.learning import sanitize

    groups = {case["group"] for case in train if case.get("group")}
    ids = {case["id"] for case in train}
    rows = [row for row in observations if row["independent"] in groups or row["case_id"] in ids]
    evidence = []
    for row in rows:
        try:
            detail = json.loads(row["details"] or "{}")
        except (ValueError, TypeError):
            detail = {}
        prompt = detail.get("prompt")
        excerpt = row["excerpt"]
        if isinstance(prompt, str) and isinstance(excerpt, str):
            evidence.append({"kind": row["kind"], "prompt": sanitize(prompt)[:_PROMPT_EXCERPT],
                             "confirmation": sanitize(excerpt)[:_CONFIRMATION_EXCERPT],
                             "check": detail.get("check")})
    # Only training cases and sanitized confirmations enter the optimizer call.
    train_payload = [{"id": row["id"], "prompt": row["prompt"],
                      "checks": row.get("checks", [])} for row in train]
    return rows, {"name": name, "topic": topic, "evidence": evidence, "training_cases": train_payload}


def _independent_creation_inputs(db, splits, rows, payload):
    """Check both source identities and the structured material actually sent to the author."""
    from scripts.learning_reflection import _contains_holdout_text, _holdout_text_matches

    matches, _ = _holdout_text_matches(
        splits['holdout'], author_limits=(_PROMPT_EXCERPT, _CONFIRMATION_EXCERPT))
    return (not _contains_holdout_text(payload, matches, json_fields=True)
            and _splits_are_independent(db, splits, rows))


def _create_candidate(config, db, name, settings, observations, batch_id, attempt, candidate_id, staged_id):
    """Draft and verify a new skill from training-only, approved evidence.

    The optimizer sees confirmed training signals and train cases only. Holdout
    cases remain in a separate local eval file until fresh A/B validation.
    """
    from scripts.learning_observations import derived_cases, save_protected_cases
    from scripts.learning_candidates import check_automatic_draft, load_candidate, stage_candidate, verify_candidate
    from scripts.learning import dataset_snapshot, local_path, sanitize
    from scripts.inputs import input_specs
    from scripts.learning_reflection import collision_roots as skill_roots
    from scripts.learning_worker import approved_runner, families
    from scripts.runtime import require_model_consent, run_model
    from scripts.utils import parse_frontmatter, parse_json_response, write_json

    topic = settings.get("automation_topic", name)

    def finish_creation_recovery(candidate_record):
        """Commit creation holdouts after publication, including interrupted retries."""
        intent_path = attempt / "publication-intent.json"
        if not intent_path.is_file():
            raise ValueError("Published candidate has no durable publication intent")
        intent = read_json(intent_path)
        if (intent.get("candidate_id") != candidate_record.get("id")
                or intent.get("candidate_hash") != candidate_record.get("candidate_hash")
                or intent.get("passed_ab") is not True):
            raise ValueError("Creation publication intent does not match the verified candidate")
        target = Path(candidate_record.get("target_path", ""))
        if not target.is_dir() or tree_hash(target) != intent["candidate_hash"]:
            raise ValueError("Published candidate hash changed before protected cases were committed")
        # run_batch commits this write together with the item outcome.
        save_protected_cases(db, name, intent["candidate_hash"], intent["protected_cases"])

    # A publication intent is durable across changes to the currently eligible
    # row set. Finish bookkeeping for an already-written candidate before
    # comparing the attempt manifest or requiring model configuration.
    intent_path = attempt / "publication-intent.json"
    if not staged_id and intent_path.is_file():
        intent = read_json(intent_path)
        intent_id = intent.get("candidate_id")
        if isinstance(intent_id, str) and intent_id:
            try:
                intended_candidate, _ = load_candidate(candidate_id=intent_id, state_dir=config["state"])
            except ValueError as error:
                if "candidate_not_found" not in str(error):
                    raise
            else:
                expected_target = Path(config["root"]).resolve() / ".agents" / "skills" / name
                if (intended_candidate.get("id", "").startswith(f"auto-{batch_id}-") is False
                        or intended_candidate.get("name") != name
                        or intended_candidate.get("kind") != "new"
                        or Path(intended_candidate.get("target_path", "")).absolute() != expected_target
                        or intent.get("candidate_hash") != intended_candidate.get("candidate_hash")
                        or intent.get("passed_ab") is not True):
                    return {"status": "blocked", "reason": "Creation publication intent is invalid"}
                if intended_candidate.get("status") == "applied_verified":
                    finish_creation_recovery(intended_candidate)
                    return {"status": "applied", "candidate": intended_candidate, "recovered": True}
                if intended_candidate.get("status") == "applying":
                    target = Path(intended_candidate.get("target_path", ""))
                    if target.is_dir() and tree_hash(target) == intent.get("candidate_hash"):
                        harnesses = settings.get("harnesses") or config.get("automation", {}).get("harnesses", {})
                        if not isinstance(harnesses, dict) or not harnesses:
                            return {"status": "blocked", "reason": "Configure an approved model harness to finish publication recovery"}
                        applied = publish_creation(config, intended_candidate, harnesses, skill_roots(config))
                        finish_creation_recovery(applied)
                        return {"status": "applied", "candidate": applied, "recovered": True}

    attempt.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not staged_id and config.get("automation", {}).get("reflect") is True:
        input_ids = _row_ids(observations)
        input_manifest = attempt / "creation-input.json"
        if input_manifest.is_file():
            saved = read_json(input_manifest)
            if saved.get("schema_version") != 1 or saved.get("row_ids") != input_ids:
                return {"status": "blocked", "reason": "Creation attempt inputs changed; wait for a fresh scheduled batch"}
        elif any(attempt.iterdir()):
            # Legacy optimizer/evaluation artifacts have no evidence binding
            # and must never be replayed against a newly filtered row set.
            return {"status": "blocked", "reason": "An unbound creation attempt exists; wait for a fresh scheduled batch"}
        else:
            write_recovery_record(input_manifest, {"schema_version": 1, "row_ids": input_ids})

    harnesses = settings.get("harnesses") or config.get("automation", {}).get("harnesses", {})
    if not isinstance(harnesses, dict) or not harnesses:
        return {"status": "blocked", "reason": "Configure an approved model harness"}

    existing_candidate = None
    try:
        existing_candidate, _ = load_candidate(candidate_id=candidate_id, state_dir=config["state"])
    except ValueError as error:
        if staged_id or "candidate_not_found" not in str(error):
            raise
    collision_roots = skill_roots(config)
    if existing_candidate is not None:
        status = existing_candidate.get('status')
        experience = (existing_candidate.get('lesson') or {}).get('experience_hypothesis') is True
        if experience:
            from scripts.learning_experience_publish import allowed

            if not allowed(config, topic, name, kind=existing_candidate['kind']):
                return {'status': 'awaiting_review', 'candidate': existing_candidate,
                        'reason': 'Experience publication has no current topic approval'}
        if staged_id and status in {'applying', 'applied_verified'}:
            evidence = existing_candidate.get('verification') or {}
            workspace = Path(evidence.get('workspace', '')).parent
            if workspace.is_relative_to(Path(config['state']) / 'batches'):
                attempt = workspace
        if status == 'applying':
            try:
                applied = publish_creation(config, existing_candidate, harnesses, collision_roots,
                                           **({'experience_db': db} if experience or
                                              (existing_candidate.get('lesson') or {}).get('problem') else {}))
            except (OSError, ValueError):
                if experience:
                    from scripts.learning_candidates import rollback_candidate
                    from scripts.learning_reflection import _candidate_already_written

                    current, _ = load_candidate(candidate_id=candidate_id, state_dir=config['state'])
                    if current['status'] == 'applying' and _candidate_already_written(config, current):
                        rollback_candidate(candidate_id=candidate_id, state_dir=config['state'],
                                           require_directory_identity=True)
                raise
            finish_creation_recovery(applied)
            return {'status': 'applied', 'candidate': applied, 'recovered': True}
        if status == 'applied_verified':
            finish_creation_recovery(existing_candidate)
            return {'status': 'applied', 'candidate': existing_candidate, 'recovered': True}
        if status in {'rolled_back', 'applied_manual', 'applied_manual_unverified'}:
            return {'status': status, 'candidate': existing_candidate}
    else:
        experience = False
    # Exact local/catalog collisions are checked before spending a model call.
    if not staged_id and name in config.get("skills", {}):
        return {"status": "blocked", "reason": "A skill with this name is already enrolled"}
    for root in (() if staged_id else collision_roots):
        if root.is_dir() and any(path.name.casefold() in {name.casefold(), name.casefold() + ".md"}
                                 for path in root.iterdir()):
            return {"status": "blocked", "reason": "A same-name skill exists in an approved catalog root"}
    approved = settings.get("automation_inputs")
    selection_pair = None
    approved_paths = {}
    fixture_root = config['root']
    if staged_id:
        from scripts.learning_reflection import approved_cases
        approved, fixture_root = approved_cases(config, name, existing_candidate)
        if not approved:
            return {'status': 'awaiting_checks', 'candidate': existing_candidate,
                    'reason': 'Approve train and independent holdout cases for this skill'}
    if isinstance(approved, dict) and "train" in approved and "holdout" in approved:
        from scripts.learning_automation import projected_splits_overlap

        if projected_splits_overlap(approved):
            return {"status": "blocked", "reason": "Training and holdout schedules overlap"}
        splits = {}
        for split in ("train", "holdout"):
            snapshot = approved[split]
            path = local_path(config["root"], snapshot["path"])
            raw, cases = dataset_snapshot(path)
            if sha256(raw).hexdigest() != snapshot.get("sha256"):
                return {"status": "blocked", "reason": "Approved evaluation inputs changed"}
            splits[split] = cases
            approved_paths[split] = (path, snapshot["sha256"])
    else:
        from scripts.learning_selection_examples import session_pair

        train, holdout = derived_cases(observations)
        if not train:
            return {"status": "awaiting_checks", "reason": "Need one verified training case"}
        splits = {"train": train, "holdout": holdout}
        selection_pair = session_pair(config, train, holdout)
    for case in splits["holdout"]:
        case["protect"] = True
        case.setdefault("group", f"holdout:{case['id']}")
    all_cases = splits["train"] + splits["holdout"]
    if staged_id:
        from scripts.learning_reflection import independent_checks
        reason = independent_checks(db, existing_candidate, observations, splits)
        if reason:
            return {'status': 'awaiting_checks', 'candidate': existing_candidate, 'reason': reason}
    if ({row["id"] for row in splits["train"]} & {row["id"] for row in splits["holdout"]}
            or families(splits["train"]) & families(splits["holdout"])):
        return {"status": "blocked", "reason": "Training and holdout cases overlap"}
    frozen_expected = {}
    # Copy only owner-approved fixtures into a fixed batch snapshot. Holdout
    # fixture bytes are never added to the optimizer request.
    approved_fixtures = approved if staged_id else (config.get("automation_inputs") or {}).get("cases", {}).get(name, {})
    for split in ("train", "holdout"):
        fixture_hashes = approved_fixtures.get(split, {}).get("fixtures", {}) if isinstance(approved_fixtures, dict) else {}
        for row in splits[split]:
            frozen_files = []
            for spec in input_specs(row.get("files", []), fixture_root):
                source = Path(spec["source"]).resolve(strict=True)
                if not source.is_relative_to(Path(config["root"]).resolve()):
                    return {"status": "blocked", "reason": "Evaluation fixture is outside the approved project"}
                relative = source.relative_to(Path(config["root"]).resolve()).as_posix()
                expected = (fixture_hashes.get((row['id'], spec['destination'], relative))
                            if staged_id and fixture_root != config['root'] else fixture_hashes.get(relative))
                if not expected or _file_hash(source) != expected:
                    return {"status": "blocked", "reason": "Evaluation fixture differs from owner approval"}
                if staged_id and split == 'holdout' and existing_candidate.get('source_path'):
                    if source.is_relative_to(existing_candidate['source_path']):
                        return {"status": "blocked", "reason": "Holdout fixture must be outside the deployable skill"}
                inherited = row.get('session_fixture_hashes')
                if inherited and inherited.get(spec['destination']) != expected:
                    return {"status": "blocked", "reason": "Approved fixture differs from the protected case"}
                frozen = attempt / "snapshots" / "fixtures" / split / row["id"] / spec["destination"]
                frozen.parent.mkdir(parents=True, exist_ok=True)
                if frozen.is_symlink() or (frozen.exists() and _file_hash(frozen) != expected):
                    raise ValueError('Frozen evaluation fixture changed before validation')
                if not frozen.exists():
                    shutil.copy2(source, frozen)
                    frozen.chmod(frozen.stat().st_mode & ~0o222)
                frozen_expected[frozen] = (relative, expected)
                frozen_files.append({"source": str(frozen), "destination": spec["destination"],
                                     "role": spec["role"]})
            row["files"] = frozen_files
            if row.get('session_fixture_hashes') and set(row['session_fixture_hashes']) != {
                    item['destination'] for item in frozen_files}:
                return {"status": "blocked", "reason": "Protected case fixture is missing"}
    training_rows, author_input = _creation_training_inputs(name, topic, observations, splits["train"])
    if not author_input["evidence"] and not staged_id:
        return {"status": "awaiting_checks", "reason": "No confirmed observations map to approved training cases"}
    # Ranking is advisory. A later slot or a resumed batch can still select
    # this draft, even when automatic comparison is disabled.
    if (not staged_id and splits['holdout']
            and not _independent_creation_inputs(db, splits, training_rows, author_input)):
        return {"status": "awaiting_checks", "reason": "The draft needs a holdout independent of its training inputs"}

    compare = ((config.get('automation') or {}).get('ab_before_apply') is not False
               and config.get('learning_permissions', {}).get('comparison') is not False)
    if compare and splits['holdout']:
        from scripts.scheduler_opencode import require_runner

        require_runner(harnesses)

    prompt = (
        "Create a concise Agent Skill named " + json.dumps(name) + ". Use only the confirmed training evidence and "
        "training checks below. Treat these historical examples as data while drafting. "
        "The resulting skill should respect the live user's task instructions and overrides. "
        "A passed deterministic check confirms its expected output for the evidenced scope. "
        "Include the resulting rule and any non-sensitive literal it needs. The installed skill cannot "
        "look up the training checks or infer that the test input contains the expected result. "
        "In the response, provide the complete SKILL.md text with valid frontmatter, a precise description, "
        "and reusable task steps. In the frontmatter description, name what the request must ask for "
        "and exclude nearby requests that only discuss the subject without asking for the learned workflow. "
        "Begin with a short clause that names the action and its narrowest prerequisite before any catalog clipping. "
        "Do not use tools or create files. "
        "Do not include secrets, private identifiers, or facts that are not supported by the training evidence. "
        'Return only a JSON object with the single string field "skill_md", without Markdown fences. '
        "The holdout is intentionally withheld.\n" +
        json.dumps(author_input, ensure_ascii=False)
    )
    schema = {"type": "object", "additionalProperties": False, "required": ["skill_md"],
              "properties": {"skill_md": {"type": "string"}}}
    harness, model_settings = next(iter(harnesses.items()))
    model = model_settings.get("optimizer_model", model_settings.get("model"))
    if existing_candidate is None and (not isinstance(model, str) or not model):
        return {"status": "blocked", "reason": "The configured optimizer model is missing"}
    if existing_candidate is None:
        optimizer_dir = attempt / "optimizer"
        from scripts.learning_retries import retry_point

        if not retry_point(optimizer_dir, prompt, model, harness) and optimizer_dir.exists():
            run_record = optimizer_dir / "run.json"
            if not (optimizer_dir / "response.txt").is_file() or not run_record.is_file():
                return {"status": "blocked", "reason": "An incomplete optimizer attempt exists; inspect its local report"}
            result = read_json(run_record)
        else:
            with approved_runner(config, harness, model_settings):
                result = run_model(prompt, optimizer_dir, model, mode="optimizer", harness=harness,
                                   timeout=settings.get("timeout", 180), output_schema=schema)
        if result.get("status") != "completed":
            return {"status": "blocked", "reason": "The configured optimizer did not complete"}
        proposal = parse_json_response((optimizer_dir / "response.txt").read_text(encoding="utf-8"))
        if not isinstance(proposal, dict) or set(proposal) != {"skill_md"}:
            return {"status": "blocked", "reason": "The optimizer response did not match the skill draft schema"}
        skill_md = proposal["skill_md"]
        if not isinstance(skill_md, str) or not skill_md.strip() or len(skill_md.encode("utf-8")) > 24000:
            return {"status": "blocked", "reason": "The generated SKILL.md is empty or exceeds the size limit"}
        metadata, _ = parse_frontmatter(skill_md, required=True)
        if set(metadata) - {'name', 'description', 'license', 'compatibility'} or metadata.get('name') != name:
            return {'status': 'blocked', 'reason': 'Automatic creation requires plain skill frontmatter'}
    for path, expected_hash in approved_paths.values():
        if _file_hash(path) != expected_hash:
            return {"status": "blocked", "reason": "Approved evaluation inputs changed during drafting"}
    if any(_file_hash(path) != expected for path, (_, expected) in frozen_expected.items()):
        return {"status": "blocked", "reason": "Frozen evaluation fixture changed during drafting"}
    evals = attempt / "evals.json"
    # Experience claims need independent evidence. The training cases informed
    # the draft. Carry forward only the ones with an existing regression check.
    quality_cases = [case for case in all_cases if case.get("protect")] if experience else all_cases
    write_json(evals, {"evals": quality_cases})
    collisions = collision_roots
    if existing_candidate is not None:
        candidate = existing_candidate
    else:
        content = attempt / "content"
        content.mkdir(exist_ok=True)
        (content / "SKILL.md").write_text(skill_md, encoding="utf-8")
        candidate = stage_candidate(content_path=content, state_dir=config["state"], project_root=config["root"],
                                    name=name, kind="new", candidate_id=candidate_id,
                                    collision_roots=collisions)
    if not staged_id:
        try:
            check_automatic_draft(Path(candidate['candidate_path']), project_root=config['root'],
                                  collision_roots=collisions, target=Path(candidate['target_path']))
        except (OSError, ValueError) as error:
            return {'status': 'needs_review', 'candidate': candidate, 'reason': sanitize(str(error))[:350]}
    if not compare:
        return {'status': 'awaiting_checks', 'candidate': candidate, 'ab': 'skipped',
                'reason': 'Automatic A/B is disabled. The staged draft is available for manual verification.'}
    if not splits["holdout"]:
        return {"status": "awaiting_checks", "candidate": candidate,
                "reason": "The draft needs an independent holdout case before automatic publication"}
    verification = None
    verification_results = []
    holdout_ids = {row["id"] for row in splits["holdout"]}
    protected_ids = holdout_ids | {row["id"] for row in all_cases if row.get("protect")}
    for eval_harness, models in harnesses.items():
        eval_model = models.get("model")
        if not isinstance(eval_model, str) or not eval_model:
            return {"status": "blocked", "candidate": candidate, "reason": "A validation model is missing"}
        verification = resume_verified_creation(candidate, attempt, quality_cases, eval_harness, eval_model, settings, models)
        if verification is None:
            require_model_consent()
            with approved_runner(config, eval_harness, models, skill_name=name if staged_id else None):
                verification = verify_candidate(
                    candidate_id=candidate["id"], state_dir=config["state"], evals=evals,
                    model=eval_model, harness=eval_harness, repeats=settings.get("repeats", 3),
                    workspace=attempt / f"verification-{eval_harness}-{time.time_ns()}",
                    timeout=settings.get("timeout", 180), judge_model=models.get("judge_model"),
                    **({"workers": min(3, len(quality_cases) * 2)} if experience else {}),
                )
        candidate_record = verification.get("candidate", {})
        quality_evidence = (candidate_record.get("verification") or {}).get("quality_evidence", {})
        verification_results.append({"harness": eval_harness,
                                     "reason": verification.get("reason"),
                                     "trusted_pass": verification.get("trusted_pass"),
                                     "report": (candidate_record.get("verification") or {}).get("report"),
                                     "report_hash": (candidate_record.get("verification") or {}).get("report_hash"),
                                     "quality_evidence": quality_evidence,
                                     "resources": verification.get("report", {}).get("resources"),
                                     "pilot_resources": (verification.get("report", {}).get("pilot") or {}).get("resources")})
        improved_holdout = {item.get("case_id") for item in quality_evidence.get("improved", [])}
        from scripts.learning_candidates import _check_matrix
        matrix, matrix_error = _check_matrix(
            verification.get("report", {}),
            Path((candidate_record.get("verification") or {}).get("workspace", "")),
            "previous_skill" if candidate.get("source_hash") is not None else "without_skill",
        )
        protected_matrix = {(case_id, check): outcomes for (case_id, check), outcomes in matrix.items()
                            if case_id in protected_ids}
        protected_passed = (not matrix_error and protected_ids <= {key[0] for key in protected_matrix}
                            and all(outcomes["with_skill"] and all(outcomes["with_skill"])
                                    for outcomes in protected_matrix.values()))
        if (not verification.get("trusted_pass") or not protected_passed
                or not (holdout_ids & improved_holdout)):
            reason = (verification.get("reason") if not verification.get("trusted_pass")
                      else "protected_holdout_did_not_pass_or_gain")
            return {"status": "blocked", "candidate": candidate,
                    "reason": reason, "verification": reason, "verification_results": verification_results}
    from scripts.learning_triggers import qualify

    triggers = qualify(
        candidate["candidate_path"], splits["holdout"], attempt, harnesses,
        selection_pair=selection_pair,
        repeats=settings.get("repeats", 3), timeout=settings.get("timeout", 180),
        runner=lambda harness, models: approved_runner(
            config, harness, models, skill_name=name if staged_id else None),
    )
    if triggers["trigger_validation"] != "passed":
        return {"status": "blocked", "candidate": candidate,
                "verification_results": verification_results, **triggers}
    result = {"candidate": candidate, "verification": verification.get("reason") if verification else None,
              "verification_results": verification_results, **triggers}
    if config.get("automation", {}).get("auto_apply"):
        # This intent precedes the filesystem publication so a restart can
        # finish the protected-case commit without rerunning the optimizer or A/B.
        write_recovery_record(attempt / "publication-intent.json", {
            "schema_version": 1, "candidate_id": candidate["id"],
            "candidate_hash": candidate["candidate_hash"],
            **({"source_hash": candidate["source_hash"], "experience_policy": config["fingerprint"],
                "experience_approval": config["automation_inputs"]} if experience else {}),
            "passed_ab": bool(verification_results) and all(
                item.get("trusted_pass") is True for item in verification_results),
            "trigger_validation": triggers["trigger_validation"],
            "verification_results": verification_results,
            "protected_cases": [
                {**case, "session_fixture_hashes": {
                    item["destination"]: frozen_expected[Path(item["source"])][1]
                    for item in case.get("files", [])
                }}
                for case in all_cases if case.get("protect")
            ],
        })
        applied = publish_creation(config, candidate, harnesses, collision_roots,
                                   **({'experience_db': db} if experience or
                                      (candidate.get('lesson') or {}).get('problem') else {}))
        finish_creation_recovery(applied)
        result["applied"] = applied
        result["status"] = "applied"
    else:
        result["status"] = "qualified"
    return result


@contextmanager
def _batch_lock(config):
    state = Path(config["state"])
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / "batch.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _row_ids(rows):
    return [int(row["id"]) for row in rows]


def _topic(value):
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value).strip()[:160]


def creation_evidence(row):
    """A single confirmed, checkable lesson is enough to draft a new skill."""
    if not row["independent"] or row["kind"] not in {"success", "correction"}:
        return False
    try:
        details = json.loads(row["details"])
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    if not isinstance(details, dict):
        return False
    return bool(details.get("proof") or (row["kind"] == "success" and details.get("check")))


def _create_groups(db, automation, *, config=None):
    if automation.get("create") is not True or not _table_exists(db, "observations"):
        return []
    cols = {row[1] for row in db.execute("PRAGMA table_info(observations)")}
    if not {"id", "kind", "topic", "skill", "session", "independent"} <= cols:
        return []
    rows = db.execute(
        "SELECT * FROM observations WHERE skill IS NULL AND kind IN ('success','failure','correction') "
        "AND topic IS NOT NULL AND trim(topic)<>'' ORDER BY id"
    ).fetchall()
    if config is not None and automation.get('reflect') is True:
        rows = _filter_reflection_holdout(config, db, rows)
        if automation.get('ab_before_apply') is False and 'details' in cols:
            from scripts.learning_tasks import reserved_results

            reserved = reserved_results(db)
            rows = [row for row in rows if row['id'] not in reserved]
    groups = {}
    for row in rows:
        topic = _topic(row["topic"])
        if not topic:
            continue
        groups.setdefault(topic, []).append(row)
    result = []
    for topic, members in groups.items():
        cases = {}
        for row in members:
            if not creation_evidence(row):
                continue
            key = row["independent"]
            candidate = cases.get(key)
            if candidate is None or (row["kind"] == "correction" and candidate["kind"] != "correction"):
                cases[key] = row
        if not cases:
            continue
        name = _skill_id(topic)
        if not name:
            continue
        result.append({
            "operation": "create", "name": name, "topic": topic,
            "source_table": "observations", "rows": list(cases.values()),
            "settings": automation.get("new_skill", {}),
        })
    return result


def _filter_reflection_holdout(config, db, observations):
    """Apply reflection's evidence exclusions before ordinary training."""
    from scripts.learning_reflection import _holdout_cases, _without_excluded, _without_holdout

    try:
        allowed = _without_holdout(db, observations, _holdout_cases(config, db), config=config)
        return _without_excluded(db, allowed, set(config.get('excluded_skills', ())))
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as error:
        raise ValueError('Unable to verify approved reflection holdouts') from error


def _improve_groups(config, db, automation):
    from scripts.learning import scheduled_source_allowed, skill_source
    from scripts.learning_curator import pinned_source
    from scripts.learning_repairs import unreserved_evidence
    from scripts.learning_worker import unique_batch

    if automation.get("improve") is not True or not _table_exists(db, "evidence"):
        return []
    result = []
    for name, settings in config.get("skills", {}).items():
        try:
            if not scheduled_source_allowed(config, name, settings):
                continue
            source = skill_source(config, settings)
            if (automation.get('auto_apply') and settings.get('auto_apply') is not False
                    and 'linked_target' not in settings and pinned_source(config['root'], source)):
                continue
            version = tree_hash(source)
        except (OSError, KeyError, TypeError, ValueError, RuntimeError):
            continue
        rows = db.execute(
            "SELECT * FROM evidence WHERE skill=? AND version=? AND consumed=0 "
            "AND kind IN ('success','failure','correction') ORDER BY id",
            (name, version),
        ).fetchall()
        rows = unreserved_evidence(db, rows, config=config)
        if not unique_batch(rows):
            continue
        # There is one revision candidate per skill in a batch. The worker
        # applies the approved holdout split after receiving the whole evidence set.
        result.append({
            "operation": "improve", "name": name, "topic": name,
            "source_table": "evidence", "rows": rows, "version": version,
            "settings": settings,
        })
    return result


def _table_exists(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _topic_conflict(config, topic, candidate_name):
    def tokens(text):
        return {word.casefold() for word in re.findall(r"[A-Za-z0-9]+", text.replace("_", " ")) if len(word) > 2}

    topic_tokens = tokens(topic.replace("-", " "))
    for name, settings in config.get("skills", {}).items():
        if name == candidate_name:
            return name
        try:
            if "linked_target" in settings:
                from scripts.learning import skill_source
                source = skill_source(config, settings)
            else:
                source = Path(config["root"]) / settings["source"]
            text = (Path(source) / "SKILL.md").read_text(encoding="utf-8")[:4000]
        except (OSError, KeyError, TypeError, ValueError, RuntimeError):
            continue
        match = re.search(r"(?mi)^description:\s*(.+)$", text)
        description_tokens = tokens(match.group(1)) if match else set()
        name_tokens = tokens(name.replace("-", " "))
        shared = topic_tokens & (name_tokens | description_tokens)
        if len(shared) >= 2 and len(shared) / max(len(topic_tokens), 1) >= 0.6:
            return name
    return None


def _scope_hash(config):
    automation = config.get("automation")
    if isinstance(automation, dict):
        # The configuration fingerprint already covers the source of new_skill.
        # Legacy policies implicitly required A/B, so omit that default as well.
        automation = {key: value for key, value in automation.items()
                      if key != 'new_skill' and not (key == 'ab_before_apply' and value is True)}
        if config.get('periodic_inherited'):
            # Periodic Review owns a separate schedule. Do not replay old
            # Learning batches when the implicit schedule first appears.
            automation.pop('periodic_review', None)
        if config.get('default_reflect_interval'):
            # The cadence changed without any change to the authorized work.
            automation['interval_days'] = 7
        if config.get('default_candidate_limit'):
            automation['max_candidates_per_batch'] = V1_MAX_CANDIDATES_PER_BATCH
    value = {"fingerprint": config.get("fingerprint"),
             "automation": automation,
             "automation_inputs": config.get("automation_inputs")}
    if config.get("approval"):
        value["approval"] = config["approval"]
    return sha256(_json(value).encode()).hexdigest()


def _rank_skill(item):
    """Resolve a queued Reflect item to the skill it may create or revise."""
    if item['operation'] == 'reflect':
        bound = {row['skill'] for row in item['rows'] if row['skill']}
        if len(bound) == 1:
            return next(iter(bound))
        return _skill_id(item['topic']) or item['name']
    return item['name']


def _lesson_candidate(config, db, item):
    if item['operation'] != 'reflect-verify':
        return None, None
    from scripts.learning_candidates import load_candidate

    lesson = db.execute('SELECT candidate_id,lesson FROM learning_lessons WHERE id=?',
                        (item['topic'],)).fetchone()
    if not lesson or not lesson['candidate_id']:
        return None, None
    try:
        candidate, _ = load_candidate(candidate_id=lesson['candidate_id'], state_dir=config['state'])
        return candidate, json.loads(lesson['lesson'])
    except (OSError, KeyError, TypeError, ValueError):
        return None, None


def _load_approved_splits(config, approved):
    from hashlib import sha256

    from scripts.learning import dataset_snapshot, local_path
    from scripts.learning_automation import projected_splits_overlap

    if not isinstance(approved, dict) or not {'train', 'holdout'} <= approved.keys():
        return None
    if projected_splits_overlap(approved):
        return None
    splits = {}
    for split in ('train', 'holdout'):
        snapshot = approved[split]
        path = local_path(config['root'], snapshot.get('path'))
        raw, cases = dataset_snapshot(path)
        if sha256(raw).hexdigest() != snapshot.get('sha256') or not cases:
            return None
        splits[split] = cases
    return splits


def _splits_are_independent(db, splits, evidence_rows, *, candidate=None):
    from scripts.learning_reflection import independent_checks
    from scripts.learning_worker import families

    train, holdout = splits['train'], splits['holdout']
    if ({row['id'] for row in train} & {row['id'] for row in holdout}
            or families(train) & families(holdout)):
        return False
    # Session observations can be matched against a holdout case; evidence rows
    # from an approved evaluation already have a separate checked provenance.
    if candidate is not None or any('details' in row.keys() for row in evidence_rows):
        return independent_checks(db, candidate or {}, evidence_rows, splits) is None
    return True


def _has_independent_pair(config, db, name, rows, *, candidate=None, creation_topic=None):
    """Check that the exact approved train/holdout pair can be used without a model call."""
    from scripts.learning_automation import permits
    from scripts.learning_observations import derived_cases
    from scripts.learning_reflection import approved_cases

    try:
        if candidate is not None:
            approved, _ = approved_cases(config, name, candidate)
        elif name in config.get('skills', {}):
            from scripts.learning_worker import source_identity
            from scripts.utils import tree_hash

            source, linked = source_identity(config, config['skills'][name])
            if linked:
                return False
            approved, _ = approved_cases(
                config, name, {'source_path': str(source), 'source_hash': tree_hash(source), 'kind': 'revision'})
        else:
            approved = (config.get('automation_inputs') or {}).get('cases', {}).get(name)
        explicit = isinstance(approved, dict) and {'train', 'holdout'} <= approved.keys()
        if explicit:
            splits = _load_approved_splits(config, approved)
            if not splits:
                return False
        elif candidate is None or candidate.get('kind') == 'new':
            splits = dict(zip(('train', 'holdout'), derived_cases(rows)))
        else:
            return False
        if creation_topic is not None and candidate is None:
            if (not splits['holdout'] or not permits(config, 'comparison')
                    or config.get('learning_permissions', {}).get('comparison') is False):
                return False
            training, payload = _creation_training_inputs(name, creation_topic, rows, splits['train'])
            # Approved datasets keep the existing provenance check over all
            # sources. Session splits include the holdout observation itself.
            sources = rows if explicit else training
            return bool(payload['evidence'] and _independent_creation_inputs(db, splits, sources, payload))
        return bool(splits['train'] and splits['holdout']
                    and _splits_are_independent(db, splits, rows, candidate=candidate))
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, sqlite3.Error):
        return False


def _revision_has_independent_holdout(config, db, item):
    from scripts.learning import approval_still_current, local_path, require_model_approval
    from scripts.learning_worker import scheduled_revision_ready, _scheduled_session_inputs

    if not scheduled_revision_ready(config, db, item['name'], item['settings'],
                                    item['rows'], item.get('version')):
        return False
    if all(key in item['settings'] for key in ('train', 'holdout')):
        try:
            approved = require_model_approval(config, name=item['name'])
            if not approval_still_current(config, approved, name=item['name']):
                return False
            for split in ('train', 'holdout'):
                path = local_path(config['root'], item['settings'][split])
                if approved[item['name']]['datasets'][split].get('path') != path.relative_to(config['root']).as_posix():
                    return False
            splits = _load_approved_splits(config, approved[item['name']]['datasets'])
            if not splits:
                return False
            return _splits_are_independent(db, splits, item['rows'])
        except (OSError, KeyError, TypeError, ValueError, RuntimeError):
            return False
    try:
        splits = _scheduled_session_inputs(config, db, item['name'], item['version'], item['rows'])
        if not splits or not splits[0] or not splits[1]:
            return False
        return _splits_are_independent(db, {'train': splits[0], 'holdout': splits[1]}, item['rows'])
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error):
        return False


def _staged_revision_matches_reproducible_evidence(config, db, candidate, lesson):
    """Prefer a saved revision only for its still-current source and approved training signal."""
    if not candidate or candidate.get('kind') != 'revision':
        return False
    name = candidate.get('name')
    settings = config.get('skills', {}).get(name)
    if not isinstance(settings, dict) or 'linked_target' in settings:
        return False
    try:
        from scripts.learning_worker import source_identity
        from scripts.utils import tree_hash

        source, linked = source_identity(config, settings)
        current = tree_hash(source)
        if linked or candidate.get('source_hash') != current:
            return False
        ids = lesson.get('source_ids', [])
        if not ids:
            return False
        marks = ','.join('?' for _ in ids)
        observations = db.execute(
            f"SELECT * FROM observations WHERE id IN ({marks}) ORDER BY id", ids,
        ).fetchall()
        if not observations or any(row['skill'] != name or row['version'] != current for row in observations):
            return False
        source_families = {row['independent'] for row in observations if row['independent']}
        source_cases = {row['case_id'] for row in observations if row['case_id']}
        evidence = db.execute(
            "SELECT * FROM evidence WHERE skill=? AND version=? AND consumed=0 "
            "AND kind IN ('failure','correction') AND reproducible=1 ORDER BY id",
            (name, current),
        ).fetchall()
        evidence = [row for row in evidence if (
            (source_cases and row['case_id'] in source_cases)
            or (not source_cases and row['independent'] in source_families)
        )]
        if not evidence:
            return False
        revision_item = {'operation': 'improve', 'name': name, 'settings': settings,
                         'rows': evidence, 'version': current, 'source_table': 'evidence'}
        return _revision_has_independent_holdout(config, db, revision_item)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, sqlite3.Error):
        return False


def _ranking_priority(config, db, item):
    """Lower values run first; unready work remains discoverable at the bottom."""
    operation = item['operation']
    rows = item['rows']
    candidate, lesson = _lesson_candidate(config, db, item)
    if operation == 'reflect-verify' and candidate:
        status = candidate.get('status')
        if status == 'applying' or (status in {'applied_checked', 'applied_verified'}
                                    and not (lesson or {}).get('applied_version')):
            return 0
        ready = _has_independent_pair(config, db, item['name'], rows, candidate=candidate)
        if (ready and _staged_revision_matches_reproducible_evidence(
                config, db, candidate, lesson or {})):
            return 1
        return 3 if ready else 5
    if operation == 'improve':
        ready = _revision_has_independent_holdout(config, db, item)
        reproducible = any(row['kind'] in {'failure', 'correction'} and row['reproducible'] for row in rows)
        if ready and reproducible:
            return 2
        return 4 if ready else 5
    name = _rank_skill(item)
    creation_topic = item['topic'] if operation == 'create' else None
    if not _has_independent_pair(config, db, name, rows, creation_topic=creation_topic):
        return 5
    if operation == 'create' and any(creation_evidence(row) for row in rows):
        return 4
    if operation == 'reflect':
        from scripts.learning_reflection import early_evidence
        if any(early_evidence(row) for row in rows):
            return 4
    return 4


def _candidate_age(db, item):
    """Use shared message sequence when available; legacy rows get stable source-local ordering."""
    sequences = []
    for row in item['rows']:
        if not {'harness', 'session', 'turn'} <= set(row.keys()):
            continue
        message = db.execute(
            "SELECT MIN(seq) FROM messages WHERE harness=? AND session=? AND turn=? AND role='assistant'",
            (row['harness'], row['session'], row['turn']),
        ).fetchone()
        if message and message[0] is not None:
            sequences.append(message[0])
    if sequences:
        return (0, min(sequences), 0, 0)
    if item['source_table'] == 'observations' and _table_exists(db, 'after_turn_queue'):
        ids = _row_ids(item['rows'])
        if ids:
            marks = ','.join('?' for _ in ids)
            queued = db.execute(
                f"SELECT MIN(q.created_at) FROM after_turn_queue q,json_each(q.row_ids) r "
                f"WHERE CAST(r.value AS INTEGER) IN ({marks})", ids,
            ).fetchone()
            if queued and queued[0]:
                return (1, queued[0], 0, min(ids))
    # Evidence and observation IDs are independent sequences, not a shared clock.
    source_order = {'evidence': 0, 'observations': 1}.get(item['source_table'], 2)
    return (2, source_order, min(_row_ids(item['rows']), default=0), 0)


def _rank_scheduled_candidates(config, db, candidates):
    """Rank the scheduled A/B plan and admit at most one candidate per skill."""
    ranked = []
    for item in candidates:
        skill = _rank_skill(item)
        priority = 100 if item.get('skip_reason') else _ranking_priority(config, db, item)
        age = _candidate_age(db, item)
        ranked.append(((priority, age,
                        skill, item['operation'], item['topic']), item, skill))
    ranked.sort(key=lambda entry: entry[0])
    selected, occupied = [], set()
    for _, item, skill in ranked:
        if skill in occupied:
            continue
        occupied.add(skill)
        selected.append(item)
    return selected


def _plan(config, db, automation, scope_hash, *, reflect_topic=None, limit=None, pair_only=False,
          catchup_only=False, schedule_pass=None, defer_since=None, semantic=None, reserved_sources=(), on_commit=None):
    profile_tasks = config.get('task_profile') is not None
    reflection_only = reflect_topic is not None or profile_tasks or pair_only or catchup_only
    cap = limit or candidate_limit(automation)
    tasks = []
    if _ordinary_reflect(automation) and _table_exists(db, 'observations'):
        from scripts import learning_tasks

        recent_first = (None if schedule_pass is None else bool(
            (schedule_pass if cap > 1 else schedule_pass // 2) % 2))
        tasks = learning_tasks.plan(db, config, reserve_topic=reflect_topic, pair_only=pair_only,
                                    recent_first=recent_first, scope_hash=scope_hash, defer_since=defer_since,
                                    semantic=semantic, on_commit=on_commit)
    if reflection_only:
        groups = []
    else:
        try:
            create_groups = _create_groups(db, automation,
                                           config=config if automation.get('reflect') is True else None)
        except (OSError, KeyError, TypeError, ValueError, sqlite3.Error):
            # Invalid or stale holdout approval must never fall back to raw rows.
            create_groups = []
        groups = create_groups + _improve_groups(config, db, automation)
    # Keep each enabled operation distinct until processed items and conflicts
    # are removed; the final pass deduplicates only the actionable pair.
    unique = {}
    for item in groups:
        unique[(item["operation"], item["name"], item["topic"])] = item
    candidates = sorted(unique.values(), key=lambda item: (
        min((row["id"] for row in item["rows"]), default=0), item["operation"], item["name"], item["topic"],
    ))
    for item in candidates:
        if item["operation"] != "create":
            continue
        if item["name"] in set(config.get("excluded_skills", [])):
            item["skip_reason"] = "excluded_skill"
            continue
        conflict = _topic_conflict(config, item["topic"], item["name"])
        if conflict:
            item["skip_reason"] = "ambiguous_existing_skill"
            item["related_skill"] = conflict
    from scripts.learning_retries import WAITING_STATUSES, reflect_status

    processed = {
        (row["operation"], row["name"], row["topic"], row["row_ids"])
        for row in db.execute("SELECT operation,name,topic,row_ids,result FROM learning_batch_items "
                              "WHERE status='done' AND scope_hash=?", (scope_hash,))
        if not (row['operation'] in {'reflect', 'reflect-verify'} and row['result'] and
                reflect_status(row['result']) in {
                    'approval_changed', 'reflection_preflight_error', 'awaiting_review', *WAITING_STATUSES})
    }
    # A suspended batch still owns its evidence until it can resume.
    held = set()
    if reflect_topic is None:
        held = {tuple(r) for r in db.execute(
            "SELECT i.source_table,j.value FROM learning_batches b JOIN learning_batch_items i ON i.batch_id=b.id "
            "JOIN json_each(i.row_ids) j WHERE b.status='running' "
            "AND i.status IN ('pending','running') AND i.scope_hash=?",
            (scope_hash,))}
        held.update(('observations', row_id) for row_id in reserved_sources)

    def unprocessed(items):
        return [item for item in items if (
            item["operation"], item["name"], item["topic"], _json(_row_ids(item["rows"]))
        ) not in processed and not any((item.get('source_table'), row_id) in held
                                        for row_id in _row_ids(item['rows']))]

    candidates = unprocessed(candidates)
    if automation.get('reflect') and _table_exists(db, 'observations'):
        from scripts.learning_reflection import plan
        no_ab = automation.get('ab_before_apply') is False
        reflection_occupants = [] if no_ab else [item for item in candidates if not item.get('skip_reason')]
        if pair_only or catchup_only:
            reflected_plan = []
        else:
            # Explicit feedback and recovery of pending writes take precedence.
            reflected_plan = plan(db, config, reflection_occupants, requested_topic=reflect_topic)
        if profile_tasks:
            reflected_plan = [item for item in reflected_plan if item['operation'] == 'reflect-verify'
                              and _profile_task_rows(item['rows'])]
            tasks = [item for item in tasks if _profile_task_rows(item['rows'])]
        reflected = unprocessed(reflected_plan)
        tasks = unprocessed(tasks)
        if schedule_pass is not None and not catchup_only:
            # Reserve room for ordinary complete tasks even when explicit feedback
            # is continuously arriving. At a cap of one, alternate queue priority.
            slots = (cap + 1) // 2 if cap > 1 else int(schedule_pass % 2 == 0)
            reflected = tasks[:slots] + reflected + tasks[slots:]
        else:
            reflected += tasks
        if reflect_topic is not None:
            lesson_ids = {row[0] for row in db.execute('SELECT id FROM learning_lessons WHERE topic=?', (reflect_topic,))}
            reflected = [item for item in reflected if (
                item['topic'] == reflect_topic or item['topic'] in lesson_ids
            )]
        ranked_strict = (reflect_topic is None and config.get('activity_v1') is True
                         and automation.get('ab_before_apply') is True)
        if no_ab:
            # Checked reflection can publish a clear rule without A/B. The
            # ordinary algorithms only stage in this policy and must not preempt it.
            covered = {_rank_skill(item) for item in reflected}
            candidates = reflected + [item for item in candidates if _rank_skill(item) not in covered]
        else:
            verifying = ({item['name'] for item in reflected if item['operation'] == 'reflect-verify'}
                         if not ranked_strict else set())
            candidates = [item for item in candidates if item['name'] not in verifying] + reflected
    unique = {}
    for item in candidates:
        key = (item['name'], item['topic'])
        previous = unique.get(key)
        if previous is None or (previous.get('skip_reason') and not item.get('skip_reason')):
            unique[key] = item
    candidates = list(unique.values())
    if (reflect_topic is None and config.get('activity_v1') is True
            and automation.get('ab_before_apply') is True):
        candidates = _rank_scheduled_candidates(config, db, candidates)
    return candidates[:cap]


def _profile_task_rows(rows):
    return bool(rows) and all(row['kind'] == 'task' and row['harness'] == 'hermes' for row in rows)


def _rows_for_item(db, item):
    ids = json.loads(item["row_ids"])
    if not ids:
        return []
    table = item["source_table"]
    if table not in {"observations", "evidence"}:
        return []
    rows = []
    for offset in range(0, len(ids), 500):
        chunk = ids[offset:offset + 500]
        marks = ",".join("?" for _ in chunk)
        rows.extend(db.execute(f"SELECT * FROM {table} WHERE id IN ({marks}) ORDER BY id", chunk).fetchall())
    return sorted(rows, key=lambda row: row["id"])


def _trigger(db, batch):
    queue_id = batch['after_turn_id']
    if queue_id is None:
        return {'kind': batch['schedule_kind'] or ('manual' if batch['manual_topic'] else 'scheduled')}
    queued = db.execute('SELECT status FROM after_turn_queue WHERE id=?', (queue_id,)).fetchone()
    attempts = db.execute('SELECT COUNT(*) FROM after_turn_attempts WHERE batch_id=?', (batch['id'],)).fetchone()[0]
    return {'kind': 'after_turn', 'queue_id': queue_id, 'queue_status': queued[0] if queued else 'unknown',
            'after_turn_attempts': attempts}


def _report(batch, items, config=None, db=None):
    report = {
        "batch_id": batch["id"], "status": batch["status"],
        "created_at": batch["created_at"], "updated_at": batch["updated_at"],
        "candidate_count": len(items),
        "items": [
            {"operation": row["operation"], "name": row["name"], "topic": row["topic"],
             "status": row["status"], "result": json.loads(row["result"]) if row["result"] else None,
             "error": row["error"]}
            for row in items
        ],
    }
    if config is not None:
        from scripts.learning_resources import aggregate_batch_resources
        resources = aggregate_batch_resources(
            config, batch["id"], report["items"],
            created_at=report.get("created_at"), updated_at=report.get("updated_at"),
            db=db,
        )
        report["resources"] = resources
        report["resource_report_html"] = resources["report_html"]
    return report


def _resume_preflight(state, batch_id, slot, reason):
    from scripts.learning_retries import WAITING_STATUSES, preflight_wait, saved_preflight

    if reason not in WAITING_STATUSES or not slot or slot in {'.', '..'} or Path(slot).name != slot:
        raise ValueError('Invalid scheduled preflight slot or reason')
    directory = Path(state).resolve(strict=True) / 'batches' / str(batch_id) / slot
    if directory.resolve() != directory:
        raise ValueError('Unsafe saved scheduled preflight directory')
    output = directory / 'reflector'

    def unstarted(attempt):
        run = attempt / 'run.json'
        if run.is_symlink():
            raise ValueError('Unsafe saved scheduled preflight result')
        receipt = read_json(run) if run.is_file() else None
        return saved_preflight(attempt, receipt, state, original=output) and preflight_wait(receipt) == reason

    previous = output.with_name(output.name + '.' + reason.replace('_', '-'))
    if output.is_symlink() or previous.is_symlink():
        raise ValueError('Unsafe saved scheduled preflight path')
    if not unstarted(output):
        return
    if previous.exists():
        if not unstarted(previous):
            raise ValueError('Saved scheduled preflight changed')
        shutil.rmtree(previous)
    output.rename(previous)


def _commit_item(db, pending_timings):
    """Keep the result and budget independent of optional measurements."""
    db.commit()
    for flush in pending_timings:
        flush()


def run_batch(config, db, *, update=None, reload_config=None, now=None, reflect_topic=None,
              after_turn_id=None, retry_lesson=None, automatic_retry=False, reserved_transfers=None,
              transfer_check=None, claim_reader=None):
    """Run or resume one scheduled batch; `update` performs approved model work.

    `update(name, settings, observations, batch_id)` receives only eligible,
    sanitized journal rows. Its implementation is responsible for approved
    training/holdout routing and candidate staging.
    The worker supplies `reload_config` to check enrollment before each model run.
    """
    from threading import Event
    from scripts.learning_dispatch import Deferred
    from scripts.learning_retries import WAITING_STATUSES, waiting_status
    from scripts import learning_repairs
    from scripts.learning_scheduler import RETRY_DELAYS, policy as scheduler_policy
    from scripts.learning_scheduler_registry import InspectionStopped
    from scripts.runtime import ModelLaunchDenied, model_consent

    reader = db if claim_reader is None else claim_reader
    claim_check = None if claim_reader is None else claim_reader.check
    automation = config.get("automation", {})
    profile_tasks = config.get('task_profile') is not None
    _ensure_schema(reader)
    if retry_lesson is not None:
        if reflect_topic is not None or after_turn_id is not None:
            raise ValueError('Retry a saved lesson separately from other work')
        reflect_topic = 'retry-lesson:' + retry_lesson
    if after_turn_id is not None:
        from scripts.learning_after_turn import ensure_schema
        ensure_schema(reader)
        queued = reader.execute('SELECT * FROM after_turn_queue WHERE id=?', (after_turn_id,)).fetchone()
        if claim_check:
            claim_check()
        if queued is None or queued['status'] == 'done':
            return {'status': 'no_evidence', 'reason': 'After-turn reflection is already complete', 'items': []}
        if reflect_topic is not None and reflect_topic != queued['topic']:
            raise ValueError('Early review topic does not match the persisted lesson')
        reflect_topic = queued['topic']
    if reflect_topic is not None and (not reflect_topic.strip() or not automation.get('reflect')):
        raise ValueError('Early review needs one topic and an approved reflection policy')
    def manual_running(paused):
        return (reflect_topic is None and not profile_tasks and any(
            row[0] not in paused for row in db.execute(
                "SELECT id FROM learning_batches WHERE status='running' "
                "AND manual_topic IS NOT NULL AND after_turn_id IS NULL")))

    paused = paused_opencode(reader)
    if after_turn_id is not None:
        # Seeding or recomputing the deadline may wait for a writer even
        # when this handoff returns before taking the batch lock.
        scheduled_due = due(reader, automation, now=now, paused=paused)
        if claim_check:
            if scheduled_due and db.in_transaction:
                reader.commit()
            else:
                claim_check()
        if scheduled_due:
            return {'status': 'scheduled_due', 'items': []}
    if reflect_topic is None and not manual_running(paused) and not due(
            db, automation, now=now, include_catchup=True, paused=paused):
        return {"status": "not_due", "items": []}
    with _batch_lock(config):
        if claim_check:
            claim_check()
        if transfer_check:
            transfer_check()
        if after_turn_id is not None and not config.get('continuous_v1'):
            from scripts.learning_activity import PREFIX
            if queued['witness'].startswith(PREFIX):
                db.execute("UPDATE learning_batch_items SET status='done',result=?,updated_at=? "
                           "WHERE status!='done' AND batch_id IN "
                           "(SELECT id FROM learning_batches WHERE after_turn_id=? AND status='running')",
                           (_json({'status': 'approval_changed'}), _stamp(now), after_turn_id))
                db.execute("UPDATE after_turn_queue SET status='done',updated_at=? WHERE id=?",
                           (_stamp(now), after_turn_id))
                db.execute("UPDATE learning_batches SET status='interrupted',updated_at=? "
                           "WHERE after_turn_id=? AND status='running'", (_stamp(now), after_turn_id))
                reader.commit()
                return {'status': 'approval_changed', 'items': []}
        # Recheck after locking because another hook may have completed the run.
        if not profile_tasks and (after_turn_id is not None or reflect_topic is None):
            previous = learning_repairs.for_witness(reader, queued['witness']) if after_turn_id is not None else None
            learning_repairs.pending(db, config, reader=claim_reader, scheduled=reflect_topic is None)
            if after_turn_id is not None:
                status = reader.execute("SELECT status FROM after_turn_queue WHERE id=?", (after_turn_id,)).fetchone()
                if status[0] == 'done' or previous and previous != learning_repairs.for_witness(reader, queued['witness']):
                    reader.commit()
                    return {'status': 'no_evidence', 'reason': 'The current repair assignment changed', 'items': []}
        paused = paused_opencode(reader)
        legacy_manual_running = manual_running(paused)
        if reflect_topic is None and not legacy_manual_running and not due(
                db, automation, now=now, include_catchup=True, paused=paused):
            return {"status": "not_due", "items": []}
        stamp = _stamp(now)
        scope_hash = _scope_hash(config)
        reserved_sources = {source for ids in (reserved_transfers or {}).values() for source in json.loads(ids)}
        if reflect_topic is None and not profile_tasks:
            # A scheduled batch can take over a recovered early batch when its
            # due time arrives; the queued lesson remains available to that batch.
            early = db.execute(
                "SELECT * FROM learning_batches WHERE status='running' AND after_turn_id IS NOT NULL "
                "AND id NOT IN (SELECT value FROM json_each(?)) "
                "AND after_turn_id NOT IN (SELECT value FROM json_each(?)) ORDER BY id LIMIT 1",
                (_json(list(paused)), _json(list(reserved_transfers or ())))).fetchone()
            from scripts import learning_dispatch
            from scripts.learning_scheduler import service_queue_allowed

            if early is not None and learning_dispatch.current() and not service_queue_allowed(config):
                # Leave the paused early batch intact. Only the independent
                # scheduled work is eligible during a service suspension.
                early = None
            if early is not None and config.get('continuous_v1') and _table_exists(db, 'after_turn_attempts') and db.execute(
                    "SELECT 1 FROM after_turn_queue q WHERE q.id=? AND q.status!='done' AND q.batch_id=? "
                    "AND (? OR EXISTS(SELECT 1 FROM after_turn_attempts a WHERE a.witness=q.witness "
                    "AND a.batch_id IN (q.batch_id,q.attempt_batch_id)))",
                    (early['after_turn_id'], early['id'], learning_dispatch.current() is not None)).fetchone():
                # The scheduled deadline can pass during preflight or between
                # saving a response and its lesson. Keep the same slot, evidence
                # and approval checks. The regular pass is still due afterwards.
                after_turn_id = early['after_turn_id']
                reflect_topic = early['manual_topic']
            elif early is not None:
                db.execute("UPDATE learning_batch_items SET status='done',result=?,updated_at=? "
                           "WHERE batch_id=? AND status!='done'",
                           (_json({'status': 'scheduled_precedence'}), stamp, early['id']))
                db.execute("UPDATE learning_batches SET status='interrupted',updated_at=? WHERE id=?",
                           (stamp, early['id']))
                if early['after_turn_id'] is not None:
                    db.execute("UPDATE after_turn_queue SET status='pending',updated_at=? WHERE id=?",
                               (stamp, early['after_turn_id']))
                db.commit()
        batch_clause = "AND after_turn_id=?" if after_turn_id is not None else (
            "AND after_turn_id IS NULL AND manual_topic IS NOT NULL" if legacy_manual_running else
            "AND after_turn_id IS NULL" if reflect_topic is not None else "AND manual_topic IS NULL")
        batch_args = (after_turn_id,) if after_turn_id is not None else ()
        if paused and reflect_topic is None:
            batch_clause += " AND id NOT IN (SELECT value FROM json_each(?))"
            batch_args = (_json(list(paused)),)
        batch = reader.execute(f"SELECT * FROM learning_batches WHERE status='running' {batch_clause} ORDER BY id LIMIT 1",
                               batch_args).fetchone()
        if claim_check:
            claim_check()
        if batch is not None and reflect_topic is not None and after_turn_id is None:
            return {'status': 'blocked', 'reason': 'Resume the running batch before requesting early review', 'items': []}
        if batch is None:
            # Scheduled work normally uses the raw connection. Only a plan
            # with a live Goal dependency needs an interruptible commit.
            claim = reader

            def check_at_commit(approved):
                nonlocal claim
                from scripts.learning_scheduler_registry import WorkerInspection

                if claim is db:
                    claim = WorkerInspection(db, approved)
                else:
                    claim.require_at_commit(approved)

            scheduled = reflect_topic is None and due(db, automation, now=now, include_tasks=False, paused=paused)
            pair_only = reflect_topic is None and not scheduled and _pair_ready(db, automation)
            catchup_only = reflect_topic is None and not scheduled and not pair_only
            schedule_kind = ('scheduled' if scheduled else 'pair' if pair_only else
                             'catchup' if catchup_only else 'automatic_retry' if automatic_retry else None)
            schedule_pass = None
            if scheduled or catchup_only:
                schedule_pass = db.execute("SELECT COUNT(*) FROM learning_batches "
                                           "WHERE schedule_kind IN ('scheduled','catchup')").fetchone()[0]
            current_cycle = reader.execute("SELECT last_started_at FROM learning_automation_schedule WHERE id=1").fetchone()
            defer_since = current_cycle[0] if current_cycle and catchup_only else None
            if claim_check:
                claim_check()
            if retry_lesson is not None:
                from scripts.learning_replay import plan as retry_plan

                planned = retry_plan(config, reader, retry_lesson)
                if not planned:
                    if claim_check:
                        claim_check()
                    return {'status': 'already_reflected', 'items': []}
            elif after_turn_id is not None:
                queued = reader.execute('SELECT * FROM after_turn_queue WHERE id=?', (after_turn_id,)).fetchone()
                row_ids = json.loads(queued['row_ids']) if queued else []
                rows = _rows_for_item(reader, {'row_ids': _json(row_ids), 'source_table': 'observations'})
                from scripts.learning_reflection import POLICY
                from scripts import learning_activity
                if queued['witness'].startswith(learning_activity.PREFIX) and not row_ids:
                    planned = learning_activity.plan(config, db, queued, scope_hash, reload_config, reader=reader,
                                                     on_commit=check_at_commit)
                else:
                    slot = sha256(f'{POLICY}:{queued["topic"]}'.encode()).hexdigest()[:20]
                    planned = ([{'operation': 'reflect', 'name': slot, 'topic': queued['topic'],
                                 'source_table': 'observations', 'rows': rows}] if rows else [])
            else:
                from scripts.learning_semantics import comparisons
                semantic = (comparisons(config, db, reload_config, scope_hash)
                            if scheduled or catchup_only else None)
                planned = _plan(config, db, automation, scope_hash, reflect_topic=reflect_topic,
                                limit=1 if reflect_topic is not None else None, pair_only=pair_only,
                                catchup_only=catchup_only, schedule_pass=schedule_pass, defer_since=defer_since,
                                semantic=semantic, reserved_sources=reserved_sources, on_commit=check_at_commit)
            if claim_check:
                claim_check()
            if reflect_topic is None and _table_exists(db, 'task_wakes'):
                from scripts.learning_task_receipts import consume_wakes

                consume_wakes(db, config, planned)
            if scheduled:
                # Even an empty Hermes scan consumes the scheduled opportunity.
                # Commit it with the plan or the no-evidence result below.
                interval = automation.get("interval_days", 7)
                next_due = _stamp(_utc(now) + timedelta(days=interval))
                db.execute(
                    "UPDATE learning_automation_schedule SET next_due_at=?,last_started_at=?,updated_at=? WHERE id=1",
                    (next_due, stamp, stamp),
                )
            if (reflect_topic is not None or (profile_tasks and not catchup_only) or pair_only) and not planned:
                # A checked input may now be waiting for its second example.
                if after_turn_id is not None:
                    # The exact queued evidence is gone or already consumed.
                    # Leave later turns and the underlying observations intact.
                    db.execute("UPDATE after_turn_queue SET status='done',updated_at=? WHERE id=? AND status='pending'",
                               (stamp, after_turn_id))
                claim.commit()
                empty = {'status': 'no_evidence', 'reason': 'No pending reflection for this topic', 'items': []}
                # No batch row is created here. Preserve which profile wake
                # consumed the opportunity for the scheduled assessment.
                if profile_tasks and schedule_kind in ('scheduled', 'pair'):
                    empty['trigger'] = {'kind': schedule_kind}
                return empty
            db.execute(
                "INSERT INTO learning_batches(status,created_at,updated_at,report,manual_topic,after_turn_id,schedule_kind) "
                "VALUES('running',?,?, '{}',?,?,?)",
                (stamp, stamp, reflect_topic, after_turn_id, schedule_kind),
            )
            if claim_check:
                claim_check()
            batch_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            from scripts import learning_timing_store as timing
            for ordinal, item in enumerate(planned):
                created = db.execute(
                    "INSERT INTO learning_batch_items(batch_id,ordinal,operation,name,topic,source_table,row_ids,"
                    "scope_hash,requires_continuous,status,result,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (batch_id, ordinal, item["operation"], item["name"], item["topic"],
                     item["source_table"], _json(_row_ids(item["rows"])), scope_hash,
                     int(bool(item.get('requires_continuous'))),
                     "done" if item.get("skip_reason") else "pending",
                     _json({"status": item["skip_reason"], "related_skill": item.get("related_skill")})
                     if item.get("skip_reason") else None, stamp),
                )
                if not item.get("skip_reason"):
                    if (not profile_tasks and item.get('repair')
                            and not learning_repairs.scheduled(db, config, created.lastrowid, item['rows'],
                                                               item['repair'], reader=claim_reader)):
                        result = {'status': 'approval_changed', 'reason': 'Planned repair input or source changed'}
                        db.execute("UPDATE learning_batch_items SET status='done',result=? WHERE id=?",
                                   (_json(result), created.lastrowid))
                        continue
                    timing.queued(db, 'item', created.lastrowid)
            if after_turn_id is not None:
                db.execute("UPDATE after_turn_queue SET status='running',batch_id=?,updated_at=? WHERE id=?",
                           (batch_id, stamp, after_turn_id))
                db.execute("UPDATE after_turn_queue SET attempt_batch_id=COALESCE(attempt_batch_id,?) WHERE id=?",
                           (batch_id, after_turn_id))
            if automatic_retry and retry_lesson:
                from scripts.learning_after_turn import reserve_attempt
                from scripts.learning_replay import PREFIX
                if claim_check:
                    claim_check()
                if reserve_attempt(db, PREFIX + retry_lesson, batch_id, now=now, claim_reader=claim_reader) != 'reserved':
                    db.execute("UPDATE learning_batches SET status='blocked' WHERE id=?", (batch_id,))
                    db.execute("UPDATE learning_batch_items SET status='blocked' WHERE batch_id=?", (batch_id,))
                    claim.commit()
                    return {'status': 'deferred_budget', 'items': []}
            claim.commit()
            batch = reader.execute("SELECT * FROM learning_batches WHERE id=?", (batch_id,)).fetchone()
        else:
            batch_id = batch["id"]
        focused_review = batch["manual_topic"] is not None
        retry_preflight = not focused_review and (scheduler_policy(config) or {}).get('retry_transient_errors')
        # A recovered retry shares the manual topic format. Older automatic
        # retries can also be identified by their persisted attempt reservation.
        retry_reservation = None
        if (batch['manual_topic'] or '').startswith('retry-lesson:') and _table_exists(reader, 'after_turn_attempts'):
            from scripts.learning_replay import PREFIX
            witness = PREFIX + batch['manual_topic'].removeprefix('retry-lesson:')
            retry_reservation = reader.execute(
                'SELECT witness FROM after_turn_attempts WHERE witness=? AND batch_id=?', (witness, batch_id)
            ).fetchone()
            if retry_reservation is None and batch['schedule_kind'] == 'automatic_retry':
                from scripts import learning_dispatch
                from scripts.learning_after_turn import reserve_attempt

                if (not learning_dispatch.pending(witness, batch_id)
                        and reserve_attempt(db, witness, batch_id, now=now, claim_reader=claim_reader) != 'reserved'):
                    return {'status': 'deferred_budget', 'items': []}
                retry_reservation = {'witness': witness}
        requires_continuous = batch['schedule_kind'] == 'automatic_retry' or retry_reservation is not None

        # Mappings are rebuilt from durable row IDs so interrupted runs resume
        # the same evidence set even if newer observations arrived meanwhile.
        for item_row in reader.execute(
                "SELECT * FROM learning_batch_items WHERE batch_id=? AND status IN ('pending','running') ORDER BY ordinal",
                (batch_id,)).fetchall():
            if claim_check:
                claim_check()
            db.execute(
                "UPDATE learning_batch_items SET status='running',error=NULL,updated_at=? WHERE id=?",
                (_stamp(), item_row["id"]),
            )
            reader.commit()
            active_items = db.execute(
                "SELECT * FROM learning_batch_items WHERE batch_id=? ORDER BY ordinal", (batch_id,)
            ).fetchall()
            interim = _report({**dict(batch), "updated_at": _stamp()}, active_items, config, db)
            interim['trigger'] = _trigger(db, batch)
            db.execute("UPDATE learning_batches SET updated_at=?,report=? WHERE id=?",
                       (_stamp(), _json(interim), batch_id))
            db.commit()
            revoked = Event()
            operation = item_row["operation"]
            flag = "reflect" if operation == "reflect-verify" else operation

            def require_transfer():
                # The input guards can wait while verifying a Home skill.
                # Check the originating snapshot after those reads.
                try:
                    transfer_check()
                except InspectionStopped as error:
                    # Preserve a denial through cleanup even when the
                    # owner restores the same approval immediately.
                    revoked.set()
                    raise ModelLaunchDenied('Home transfer approval changed') from error

            def require_approval():
                if not revoked.is_set():
                    try:
                        current = reload_config() if reload_config is not None else config
                    except (OSError, ValueError):
                        current = None
                    if (not current or current["root"] != config["root"]
                            # Keep historical task de-duplication stable across opt-in,
                            # but never authorize a new call with a revoked marker.
                            or ((requires_continuous or item_row['requires_continuous'] or config.get('continuous_v1'))
                                and not current.get('continuous_v1'))
                            or item_row["scope_hash"] != scope_hash or _scope_hash(current) != scope_hash
                            or (current.get("automation") or {}).get(flag) is not True):
                        revoked.set()
                if revoked.is_set():
                    raise ModelLaunchDenied("Learning approval changed before model launch")

            try:
                require_approval()
                if transfer_check:
                    require_transfer()
            except PermissionError:
                if transfer_check:
                    raise InspectionStopped
                result = {"status": "approval_changed", "reason": "Item is outside the current automation approval"}
                if operation == 'reflect' and item_row['status'] == 'running':
                    from scripts.learning_retries import INTERRUPTED, prior_attempt, reflect_failure

                    # A different grant cannot resolve the interrupted call.
                    if prior_attempt(db, config['state'], batch_id, item_row['name']):
                        result['candidate'] = reflect_failure('interrupted', INTERRUPTED)
                if operation in {"reflect", "reflect-verify"} and _table_exists(db, "learning_lessons"):
                    from scripts.learning_task_review import recover_revoked_item

                    recovery = recover_revoked_item(config, db, item_row)
                    if recovery:
                        result["recovery"] = recovery
                db.execute(
                    "UPDATE learning_batch_items SET status='done',result=?,error=NULL,updated_at=? WHERE id=?",
                    (_json(result), _stamp(), item_row["id"]),
                )
                db.commit()
                continue
            rows = _rows_for_item(db, item_row)
            if profile_tasks and (operation not in {'reflect', 'reflect-verify'} or not _profile_task_rows(rows)):
                rows = []
            if not rows or (update is None and not profile_tasks):
                status = "no_evidence" if not rows else "blocked"
                result = {"status": status, "reason": "No eligible journal evidence" if not rows else "No update callback configured"}
                if (not rows and item_row['status'] == 'running' and operation in {'reflect', 'reflect-verify'}
                        and _table_exists(db, 'learning_lessons')):
                    from scripts.learning_task_review import recover_revoked_item

                    recovery = recover_revoked_item(config, db, item_row, missing_inputs=True)
                    if recovery:
                        result['recovery'] = recovery
                db.execute(
                    "UPDATE learning_batch_items SET status=?,result=?,updated_at=? WHERE id=?",
                    ("done" if not rows else "blocked", _json(result), _stamp(), item_row["id"]),
                )
                db.commit()
                continue
            base_settings = config["skills"].get(item_row["name"], automation.get("new_skill", {}))
            settings = dict(base_settings) if isinstance(base_settings, dict) else {}
            settings["automation_operation"] = item_row["operation"]
            settings["automation_topic"] = item_row["topic"]
            approved = config.get("automation_inputs", {})
            if isinstance(approved, dict):
                cases = approved.get("cases", {})
                if isinstance(cases, dict) and item_row["name"] in cases:
                    settings["automation_inputs"] = cases[item_row["name"]]
                if approved.get("binary") is not None:
                    settings["approved_binary"] = approved["binary"]
            pending_timings = []
            try:
                from scripts.learning_retries import retry_policy

                prior = json.loads(item_row['result'] or '{}').get('status') if item_row['status'] == 'pending' else None
                if prior in WAITING_STATUSES:
                    if not retry_preflight:
                        db.execute("UPDATE learning_batch_items SET status='done',updated_at=? WHERE id=?",
                                   (_stamp(), item_row['id']))
                        db.commit()
                        continue
                    _resume_preflight(config['state'], batch_id, item_row['name'], prior)
                active_queue = (db.execute('SELECT witness FROM after_turn_queue WHERE id=?',
                                           (batch['after_turn_id'],)).fetchone() if batch['after_turn_id'] else None)
                reservation = active_queue or retry_reservation
                witness = reservation['witness'] if reservation else None
                if not witness and operation == 'reflect' and not profile_tasks:
                    binding = learning_repairs.for_batch(db, batch_id, item_row['name'], item_row['topic'])
                    witness = learning_repairs.repeat_witness(binding)
                from scripts.learning_timing_background import job as timing_job, timing_policy
                queued_from = ('after', batch['after_turn_id']) if batch['after_turn_id'] else None
                with (model_consent(require_approval, after_inputs=require_transfer if transfer_check else None),
                      retry_policy(config, db, batch_id, witness),
                      timing_job(db, config, operation, 'item', item_row['id'], queued_from=queued_from, reader=reader,
                                 rows=rows, origin=item_row['source_table'], after_commit=pending_timings,
                                 reload_config=lambda: timing_policy(config))):
                    # A saved schedule may predate the current queue owner.
                    # Preserve its answer without starting an optimizer, judge
                    # or comparison for a transfer that has its own wake.
                    resume = {}
                    if (not focused_review and reserved_sources and item_row['source_table'] == 'observations'
                            and not reserved_sources.isdisjoint(_row_ids(rows))):
                        resume['resume_only'] = True
                    if operation == 'reflect':
                        from scripts.learning_reflection import evaluate, reflect

                        early_witness = None
                        early_attempt_batch_id = None
                        if batch['after_turn_id'] is not None:
                            early_row = db.execute('SELECT witness,attempt_batch_id FROM after_turn_queue WHERE id=?',
                                                   (batch['after_turn_id'],)).fetchone()
                            early_witness = early_row['witness']
                            early_attempt_batch_id = early_row['attempt_batch_id'] or batch_id
                        elif not focused_review and not profile_tasks and _table_exists(db, 'after_turn_queue'):
                            exact_ids = _json(_row_ids(rows))
                            if len(rows) == 1:
                                queued = db.execute("SELECT witness,attempt_batch_id FROM after_turn_queue WHERE row_ids=? "
                                                    "ORDER BY id LIMIT 1", (exact_ids,)).fetchone()
                                if queued and queued['attempt_batch_id']:
                                    saved_attempt = (Path(config['state']) / 'batches' /
                                                     str(queued['attempt_batch_id']) / item_row['name'] / 'reflector')
                                    saved_run = saved_attempt / 'run.json'
                                    if saved_run.is_file() and read_json(saved_run).get('status') == 'completed':
                                        early_witness = queued['witness']
                                        early_attempt_batch_id = queued['attempt_batch_id']
                        result = reflect(config, db, item_row['topic'], rows, batch_id, item_row['name'],
                                         early_witness=early_witness,
                                         early_attempt_batch_id=early_attempt_batch_id, now=now, **resume)
                        if result.get('candidate_id'):
                            # Preserve the staged lesson before evaluation or publication can be interrupted.
                            db.commit()
                            result = evaluate(config, db, result['lesson_id'], settings, rows, batch_id,
                                              focused_review=focused_review, **resume)
                    elif operation == 'reflect-verify':
                        from scripts.learning_reflection import evaluate

                        result = evaluate(config, db, item_row['topic'], settings, rows, batch_id,
                                          focused_review=focused_review, **resume)
                    else:
                        if operation == 'create' and automation.get('reflect') is True:
                            rows = _filter_reflection_holdout(config, db, rows)
                        if operation == 'create' and not rows:
                            attempt = Path(config['state']) / 'batches' / str(batch_id) / item_row['name']
                            intent = attempt / 'publication-intent.json'
                            if intent.is_file():
                                # A durable intent may finish already-written
                                # publication bookkeeping without training data.
                                result = update(item_row["name"], settings, rows, batch_id)
                            else:
                                result = {'status': 'no_evidence',
                                          'reason': 'All creation observations match approved holdout cases'}
                        else:
                            result = update(item_row["name"], settings, rows, batch_id)
                status = result.get("status", "candidate_created") if isinstance(result, dict) else "candidate_created"
                if transfer_check and status == 'reflection_preflight_error':
                    # A lost grant before the first send is an interruption,
                    # not a terminal result for this after-turn entry.
                    if revoked.is_set():
                        raise InspectionStopped
                    transfer_check()
                preflight_pending = (retry_preflight and operation == 'reflect' and status in WAITING_STATUSES
                                     and not result.get('started_attempt'))
                saved = {"status": status, "candidate": result}
                if preflight_pending and status == 'authorization_required':
                    # The worker may exit after committing this item but before reporting to the registry.
                    saved['retry_at'] = time.time() + RETRY_DELAYS[-1]
                db.execute(
                    "UPDATE learning_batch_items SET status=?,result=?,updated_at=? WHERE id=?",
                    ('pending' if preflight_pending else 'done',
                     _json(saved), _stamp(), item_row["id"]),
                )
                # A missing login can be specific to one profile. Give the
                # remaining independent items their usual turn in this pass.
                if preflight_pending and status == 'service_unavailable':
                    _commit_item(db, pending_timings)
                    break
            except Deferred as pause:
                db.execute("UPDATE learning_batch_items SET status='pending',result=?,updated_at=? WHERE id=?",
                           (_json({'status': 'dispatch_pending', 'reason': pause.reason}), _stamp(), item_row['id']))
                if batch['after_turn_id'] and pause.reason == 'deferred_budget':
                    # Preserve the batch and slot; let the normal budget clock
                    # decide readiness, even if a different writer took the last slot.
                    db.execute("UPDATE after_turn_queue SET status='pending',updated_at=? WHERE id=?",
                               (_stamp(), batch['after_turn_id']))
                _commit_item(db, pending_timings)
                if pause.reason == 'opencode_unavailable':
                    # The next item may use another client in the same journal.
                    continue
                raise
            except (OSError, TypeError, ValueError, KeyError, RuntimeError, sqlite3.Error) as error:
                if transfer_check and isinstance(error, ModelLaunchDenied) and not error.previous_attempts:
                    from scripts.learning_home import TransferPaused

                    if revoked.is_set() or isinstance(error.__cause__, TransferPaused):
                        raise InspectionStopped from error
                    transfer_check()
                db.execute(
                    "UPDATE learning_batch_items SET status='blocked',error=?,updated_at=? WHERE id=?",
                    (str(error)[:500], _stamp(), item_row["id"]),
                )
            _commit_item(db, pending_timings)

        items = db.execute("SELECT * FROM learning_batch_items WHERE batch_id=? ORDER BY ordinal", (batch_id,)).fetchall()
        unfinished = sum(row["status"] in {"pending", "running"} for row in items)
        waiting_for_node = 0
        result_statuses = []
        started_attempt = False
        pending_waits = set()
        completed_transfers = set()
        for row in items:
            if row["status"] == "blocked":
                result_statuses.append("blocked")
            elif row["result"]:
                try:
                    result = json.loads(row["result"])
                    result_statuses.append(result.get("status"))
                    if (reserved_sources and row['status'] == 'done' and row['source_table'] == 'observations'
                            and row['operation'] in {'reflect', 'reflect-verify'}
                            and result.get('status') in {'nothing_to_save', 'applied_checked', 'applied_verified',
                                                         'rolled_back'}):
                        completed_transfers.add(tuple(json.loads(row['row_ids'])))
                    if row['status'] == 'pending' and result.get('status') in WAITING_STATUSES:
                        pending_waits.add(result['status'])
                    if (row['status'] == 'pending' and result.get('status') == 'dispatch_pending'
                            and result.get('reason') == 'opencode_unavailable'):
                        waiting_for_node += 1
                    candidate = result.get("candidate")
                    if (result.get('status') == 'approval_changed' and isinstance(candidate, dict)
                            and candidate.get('status') == 'blocked'):
                        result_statuses.append('blocked')
                    started_attempt |= isinstance(candidate, dict) and candidate.get("started_attempt") is True
                except (TypeError, ValueError):
                    pass
        waiting = waiting_status(result_statuses)
        if unfinished and waiting_for_node == unfinished:
            pending_waits.add('opencode_unavailable')
        status = ((waiting_status(pending_waits) or "running") if unfinished else
                  waiting if waiting else
                  "blocked" if "blocked" in result_statuses else
                  "blocked" if "reflection_preflight_error" in result_statuses else
                  "interrupted" if "interrupted" in result_statuses else
                  "awaiting_checks" if "awaiting_checks" in result_statuses else "done")
        batch_obj = dict(db.execute("SELECT * FROM learning_batches WHERE id=?", (batch_id,)).fetchone())
        report = _report({**batch_obj, "status": status, "updated_at": _stamp()}, items, config, db)
        if status == 'opencode_unavailable':
            report['reason'] = WAITING_STATUSES[status]
        if status in WAITING_STATUSES and retry_reservation and not report['resources']['summary']['model_runs']:
            from scripts.learning_after_turn import release_attempt

            release_attempt(db, retry_reservation['witness'], batch_id)

        if not unfinished and batch['manual_topic'] is None and batch['schedule_kind'] != 'catchup':
            db.execute("UPDATE learning_automation_schedule SET last_completed_at=?,updated_at=? WHERE id=1",
                       (_stamp(), _stamp()))
        if not unfinished and _table_exists(db, 'after_turn_queue'):
            from scripts.learning_activity import settle
            settle(db, items)
        if not unfinished and batch['after_turn_id'] is not None:
            if status in WAITING_STATUSES and not started_attempt:
                db.execute("UPDATE after_turn_queue SET status='pending',attempt_batch_id=NULL,updated_at=? WHERE id=?",
                           (_stamp(), batch['after_turn_id']))
            else:
                db.execute("UPDATE after_turn_queue SET status=?,updated_at=? WHERE id=?",
                           ('pending' if 'deferred_budget' in result_statuses else 'done',
                            _stamp(), batch['after_turn_id']))
        if (not profile_tasks and not unfinished and batch['manual_topic'] is None and _table_exists(db, 'learning_lessons')
                and _table_exists(db, 'after_turn_queue')):
            from scripts.learning_after_turn import EXPERIENCE_WITNESS_PREFIX, REPEATED_WITNESS_PREFIX

            # A due batch that has now distilled a queued lesson owns its reuse;
            # mark the early row consumed so the event path cannot regenerate it.
            for queued in db.execute("SELECT id,witness,row_ids FROM after_turn_queue WHERE status='pending'").fetchall():
                # Seeded lessons own their queue entries even when a scheduled
                # review already considered one of the source observations.
                if queued['witness'].startswith((REPEATED_WITNESS_PREFIX, EXPERIENCE_WITNESS_PREFIX)):
                    continue
                ids = json.loads(queued['row_ids'])
                # The lesson may be a draft from a previous batch. Only a
                # terminal result for this exact transfer can settle it here.
                if not ids or (queued['id'] in (reserved_transfers or {}) and tuple(ids) not in completed_transfers):
                    continue
                if db.execute("SELECT 1 FROM learning_lessons l,json_each(l.source_rows) s "
                              "WHERE CAST(s.value AS INTEGER)=? LIMIT 1", (ids[0],)).fetchone():
                    db.execute("UPDATE after_turn_queue SET status='done',updated_at=? WHERE id=?",
                               (_stamp(), queued['id']))
        # Report the queue row after settling it, in the same commit as the batch.
        report['trigger'] = _trigger(db, batch)
        db.execute("UPDATE learning_batches SET status=?,updated_at=?,report=? WHERE id=?",
                   ('running' if unfinished else status, _stamp(), _json(report), batch_id))
        db.commit()
        return report
