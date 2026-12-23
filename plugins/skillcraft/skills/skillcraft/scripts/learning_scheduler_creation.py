"""Roll back an exact, unfinished scheduled creation after policy revocation."""

from contextlib import ExitStack, contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from scripts import learning_promotion
from scripts.learning import learning_state, read_regular, staged_candidates
from scripts.learning_batch import _skill_id
from scripts.learning_candidates import load_candidate, rollback_candidate


AUTO_ID = re.compile(r'auto-([1-9][0-9]*)-[0-9a-f]{16}')
RECOVERABLE = {'applying', 'rolling_back'}


def pending_creations(scope):
    return [item['id'] for item in staged_candidates(scope['state'], limit=None)
            if item['status'] in RECOVERABLE and item['kind'] == 'new' and not item.get('lesson')
            and AUTO_ID.fullmatch(item['id'])]


def _private_file(path):
    info = path.lstat()
    if (path.parent.resolve(strict=True) != path.parent or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise ValueError('Unsafe creation recovery file')
    return info


@contextmanager
def _existing_lock(path):
    info = _private_file(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not (os.path.samestat(info, os.fstat(fd)) and os.path.samestat(info, path.lstat())):
            raise ValueError('Creation recovery lock changed')
        yield
    finally:
        os.close(fd)


def _read_file(path):
    _private_file(path)
    snapshot = read_regular(path)
    if snapshot is None:
        raise ValueError('Missing creation recovery file')
    return snapshot[0]


def _verified_intent(attempt, record):
    intent = json.loads(_read_file(attempt / 'publication-intent.json'))
    verification = record['verification']
    workspace = Path(verification['workspace'])
    report = workspace / 'benchmark.json'
    if (intent['schema_version'] != 1 or intent['candidate_id'] != record['id']
            or intent['candidate_hash'] != record['candidate_hash'] or 'experience_policy' in intent
            or intent['passed_ab'] is not True or intent['trigger_validation'] != 'passed'
            or verification['trusted_pass'] is not True or verification['candidate_hash'] != record['candidate_hash']
            or verification['source_hash'] is not None or workspace.parent != attempt
            or not workspace.name.startswith('verification-') or verification['report'] != str(report)
            or sha256(_read_file(report)).hexdigest() != verification['report_hash']):
        return False
    results = intent['verification_results']
    return (bool(results) and all(item['trusted_pass'] is True for item in results)
            and any(item['report'] == str(report) and item['report_hash'] == verification['report_hash']
                    for item in results))


def _written_tree(record, target, promotion_state):
    promotion = record['promotion']
    stage = Path(promotion['stage_path'])
    candidate_hash, modes = record['candidate_hash'], record['candidate_modes']
    identity = promotion.get('directory_identity')
    if (not identity or promotion.get('origin') != 'scheduled' or promotion['created'] is not True
            or promotion['before_hash'] is not None
            or promotion['after_hash'] != candidate_hash or promotion['source'] != str(target)
            or promotion_state.resolve(strict=True) != promotion_state
            or not learning_promotion._valid_exchange_path(target, stage, promotion_state, 'candidate')
            or stage.is_symlink() or stage.exists()):
        return False
    if promotion['pending'] is not True and promotion['after_modes'] != modes:
        return False
    archive = record.get('rollback_stage')
    if archive:
        archive = Path(archive)
        if (record['status'] != 'rolling_back' or archive.is_symlink() or
                not learning_promotion._valid_exchange_path(target, archive, promotion_state, 'rollback')):
            return False
        if archive.exists():
            return (not target.exists() and learning_promotion.directory_identity(archive) == identity
                    and learning_promotion._matches_tree(archive, candidate_hash, modes))
    return (learning_promotion.directory_identity(target) == identity
            and learning_promotion._matches_tree(target, candidate_hash, modes))


def _recover_one(scope, db, candidate_id, require_withdrawal):
    from scripts.learning_profile import _lock_recovery_enrollment

    state, root = scope['state'], scope['root']
    candidate_file = state / 'candidates' / candidate_id / 'candidate.json'
    _private_file(candidate_file)
    record, staged = load_candidate(candidate_id=candidate_id, state_dir=state)
    name = record['name']
    target = root / '.agents' / 'skills' / name
    if (record['status'] not in RECOVERABLE or record['kind'] != 'new' or record.get('lesson')
            or record.get('requires_manual_apply') or record.get('publication') or record['source_path'] is not None
            or record['source_hash'] is not None or record.get('home_root') is not None
            or record['project_root'] != str(root) or record['target_root'] != str(target.parent)
            or record['target_path'] != str(target) or target.resolve() != target
            or record['candidate_path'] != str(staged) or type(record['record_revision']) is not int):
        return 'needs_review'
    batch = AUTO_ID.fullmatch(candidate_id)[1]
    items = db.execute("SELECT i.topic FROM learning_batch_items i JOIN learning_batches b ON i.batch_id=b.id "
                       "WHERE b.id=? AND b.status='running' AND b.manual_topic IS NULL AND b.after_turn_id IS NULL "
                       "AND i.status='running' AND i.result IS NULL AND i.error IS NULL AND i.operation='create' "
                       "AND i.source_table='observations' AND i.name=?", (batch, name)).fetchall()
    if len(items) != 1 or _skill_id(items[0][0]) != name or not _verified_intent(state / 'batches' / batch / name, record):
        return 'needs_review'
    # This is the slot acquired by apply_candidate across project and profile journals.
    slots = learning_state(root) / 'publication-slots'
    slot = sha256(str(target).encode()).hexdigest()
    change = sha256(json.dumps([None, record['candidate_hash']], separators=(',', ':')).encode()).hexdigest()
    with _existing_lock(slots / f'{slot}.lock'):
        receipt = slots / f'{slot}-{change}.json'
        if receipt.exists() or receipt.is_symlink() or not _written_tree(record, target, state / 'promotion' / candidate_id):
            return 'needs_review'
        with ExitStack() as locks:
            _lock_recovery_enrollment(root, locks)
            require_withdrawal()
            rollback_candidate(candidate_id=candidate_id, state_dir=state, expected_revision=record['record_revision'],
                               require_directory_identity=True)
    return 'rolled_back'


def recover_creations(scope, journal, *, require_withdrawal, results):
    """Record each outcome before a later candidate can interrupt recovery."""
    from scripts.learning_scheduler import _existing_journal

    found = pending_creations(scope)
    if not found:
        return results
    try:
        with (_existing_lock(scope['state'] / 'batch.lock'),
              _existing_journal(journal, scope, read_only=True) as db):
            require_withdrawal()
            db.execute('BEGIN')
            for candidate_id in found:
                try:
                    results.add(_recover_one(scope, db, candidate_id, require_withdrawal))
                except BlockingIOError:
                    results.add('busy')
                except (KeyError, OSError, TypeError, ValueError, RuntimeError):
                    results.add('needs_review')
    except BlockingIOError:
        results.add('busy')
    except (OSError, sqlite3.Error, ValueError):
        results.add('needs_review')
    return results
