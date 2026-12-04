"""Review and publish enrolled script revisions without executing the candidate."""

from contextlib import contextmanager, nullcontext
from pathlib import Path
import subprocess
import tempfile

from scripts.learning_promotion import _changed_files
from scripts.utils import tree_hash


def _static_checks(source, snapshot, record, settings):
    from scripts.learning_candidates import _mode_map
    from scripts.learning_worker import SCHEDULED_DRAFT_EDITABLE, editable_path

    patterns = settings.get('editable')
    if not isinstance(patterns, list) or not patterns or not all(isinstance(item, str) and item for item in patterns):
        raise ValueError('Automatic script publication needs explicitly approved editable paths')
    if tree_hash(source) != record['source_hash'] or tree_hash(snapshot) != record['candidate_hash']:
        raise ValueError('Static review snapshots differ from the staged revision')
    changes = _changed_files(source, snapshot)
    if not any(path.startswith('scripts/') for path in changes):
        raise ValueError('Static script publication requires a changed script')
    modes = record['candidate_modes_map']
    if any(modes.get(relative) != mode for relative, mode in _mode_map(source).items()):
        raise ValueError('Automatic script publication cannot remove files or change existing permissions')
    for relative in changes:
        path = editable_path(snapshot, relative, patterns, limits=SCHEDULED_DRAFT_EDITABLE)
        if not path.is_file() or modes[relative] & 0o7000:
            raise ValueError(f'Unsupported entry for automatic script publication: {relative}')
        with path.open('rb') as stream:
            raw = stream.read(64_001)
        if not raw or len(raw) > 64_000 or b'\0' in raw:
            raise ValueError(f'Automatic script publication needs bounded text: {relative}')
        text = raw.decode('utf-8')
        if not relative.startswith('scripts/'):
            continue
        if path.suffix == '.py':
            try:
                compile(text, relative, 'exec', dont_inherit=True)
            except SyntaxError as exc:
                raise ValueError(f'Invalid Python syntax in {relative}, line {exc.lineno}') from exc
        elif path.suffix in {'.sh', '.bash'}:
            # A noninteractive parser with no startup environment reads only
            # stdin. It never evaluates commands, substitutions, or imports.
            result = subprocess.run(['/bin/bash', '--noprofile', '--norc', '-n'], input=raw,
                                    capture_output=True, timeout=5, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
            if result.returncode or result.stderr:
                raise ValueError(f'Invalid shell syntax in {relative}')


def publish_script_draft(config, candidate, settings, *, origin, promotion_guard=None, review_evidence=()):
    """Apply one exact revision using the existing Learning approval and catalog gate."""
    from scripts.learning import approval_still_current, config_for, require_model_approval
    from scripts.compliance import require_standard
    from scripts.learning_automation import automation_approval
    from scripts.learning_candidates import _candidate_dir, apply_candidate, load_candidate
    from scripts.learning_batch import approved_catalog_probe
    from scripts.learning_reflection import collision_roots
    from scripts.learning_worker import judge_revision, selected_files, source_identity, verify_revision_receipt

    record, snapshot = load_candidate(candidate_id=candidate['id'], state_dir=config['state'])
    name = record['name']
    if record['kind'] != 'revision' or not record.get('requires_manual_apply'):
        raise ValueError('Automatic script publication requires a staged revision with script changes')
    require_standard(snapshot)
    source = Path(record['source_path'])

    def checked_policy():
        current = config_for(config['root'], trusted_internal=True)
        if not current or current['fingerprint'] != config['fingerprint']:
            raise ValueError('Owner configuration changed before script publication')
        policy = current.get('automation') or {}
        if not (policy.get('improve') and policy.get('auto_apply')):
            raise ValueError('Automatic script publication requires improve and auto_apply')
        if policy.get('ab_before_apply') is not False:
            raise ValueError('The approved Learning policy requires A/B before apply')
        if (origin not in {'scheduled', 'periodic', 'reflect'}
                or (origin == 'reflect' and not policy.get('reflect'))
                or (origin == 'periodic' and (policy.get('periodic_review') or {}).get('mode') != 'improve')):
            raise ValueError('Script publication is outside the approved Learning policy')
        current_settings = current['skills'].get(name)
        if not current_settings or not current_settings.get('editable') or current_settings.get('auto_apply') is False:
            raise ValueError('Automatic script publication needs explicitly approved editable paths and auto_apply')
        if settings.get('editable') != current_settings['editable']:
            raise ValueError('Editable paths changed before script publication')
        live, linked = source_identity(current, current_settings)
        if linked or live != source or record['target_path'] != str(source):
            raise ValueError('Skill source changed before script publication')
        if (current.get('approval') != config.get('approval')
                or current.get('automation_inputs') != config.get('automation_inputs')
                or automation_approval(current) != current.get('automation_inputs')
                or not approval_still_current(current, require_model_approval(current, name=name), name=name)):
            raise ValueError('Owner approval changed before script publication')
        return current, current_settings

    current, current_settings = checked_policy()
    policy = current['automation']
    periodic_harnesses = (policy.get('periodic_review') or {}).get('harnesses') if origin == 'periodic' else None
    harnesses = periodic_harnesses or current_settings.get('harnesses') or policy.get('harnesses')
    if not harnesses:
        raise ValueError('No approved harness for script review and catalog verification')

    def review(original, staged, revision, receipt):
        latest, approved_settings = checked_policy()
        _static_checks(original, staged, revision, approved_settings)
        if receipt is None:
            directory = _candidate_dir(config['state'], record['id']) / 'revision-reviews'
            if directory.is_symlink():
                raise ValueError('Revision review artifacts cannot be written through a symlink')
            directory.mkdir(mode=0o700, exist_ok=True)
            attempt = Path(tempfile.mkdtemp(prefix='attempt-', dir=directory))
            inputs = selected_files(original, approved_settings['editable'], ())
            receipt = judge_revision(latest, name, approved_settings, harnesses, original, staged,
                                     attempt / 'review', scheduled=False, supplied_paths=inputs,
                                     evidence=review_evidence, text_only=True)
        verify_revision_receipt(latest, approved_settings, original, staged, receipt, scheduled=False)
        return receipt

    @contextmanager
    def guard():
        with (promotion_guard() if promotion_guard is not None else nullcontext()):
            checked_policy()
            yield

    return apply_candidate(candidate_id=record['id'], state_dir=config['state'], project_root=config['root'],
                           collision_roots=collision_roots(current), enrolled_source=source,
                           catalog_probe=approved_catalog_probe(current, harnesses, name), harness=next(iter(harnesses)),
                           promotion_guard=guard, revision_review=review, origin=origin, static_script_review=True)
