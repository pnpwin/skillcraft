"""Review and publish enrolled script revisions without executing the candidate."""

from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from scripts.learning_promotion import _changed_files, tree_modes, write_recovery_record
from scripts.utils import digest, tree_hash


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


def _qualify_ab(config, name, source, snapshot, record, directory, harnesses, inputs, *,
                repeats, timeout, before_model):
    if not inputs:
        raise ValueError('Script A/B needs approved training and independent holdout cases')
    from scripts.learning_script_ab import evaluate_static_pair
    from scripts.learning_worker import families
    from scripts.utils import frontmatter

    train, holdout = inputs['train'], inputs['holdout']
    if (not train or not holdout or {row['id'] for row in train} & {row['id'] for row in holdout}
            or families(train) & families(holdout)):
        raise ValueError('Script A/B requires independent training and holdout cases')
    original_metadata, _ = frontmatter(source / 'SKILL.md', required=True)
    candidate_metadata, _ = frontmatter(snapshot / 'SKILL.md', required=True)
    if original_metadata.get('description') != candidate_metadata.get('description'):
        raise ValueError('Script A/B requires an unchanged skill description. Review selection changes separately.')
    if tree_hash(source) != record['source_hash'] or tree_hash(snapshot) != record['candidate_hash']:
        raise ValueError('Script A/B snapshots differ from the staged revision')
    original = directory / 'baseline' / name
    original.parent.mkdir()
    shutil.copytree(source, original, symlinks=True)
    if tree_hash(original) != record['source_hash']:
        raise ValueError('Source changed while freezing the script A/B baseline')
    protected = set(inputs.get('protected', ()))
    cases = [{**row, 'protect': True} if row['id'] in protected else row for row in train + holdout]
    holdout_ids = {row['id'] for row in holdout}
    comparisons = {}
    independent_gain = False
    for harness, models in harnesses.items():
        result = evaluate_static_pair(
            config, name, {'with_skill': snapshot, 'previous_skill': original},
            cases, directory / harness, harness, models, repeats=repeats, timeout=timeout,
            fixture_base=inputs['fixture_base'], before_model=before_model,
        )
        comparison = result.get('comparisons', {}).get('previous_skill', {})
        checks = comparison.get('checks', [])
        if (result.get('complete') is not True
                or result.get('snapshot_hashes') != {'with_skill': record['candidate_hash'],
                                                     'previous_skill': record['source_hash']}
                or comparison.get('paired') != len(cases) * repeats
                or not checks or {row['case_id'] for row in checks} != {row['id'] for row in cases}
                or not all(row['deterministic'] for row in checks)):
            raise ValueError(f'Script A/B is incomplete on {harness}')
        if any(row['active_passes'] < row['baseline_passes']
               or (row['protected'] and row['active_passes'] != repeats) for row in checks):
            raise ValueError(f'Script A/B found a regression or failed a protected check on {harness}')
        independent_gain |= any(row['case_id'] in holdout_ids and row['baseline_passes'] == 0
                                and row['active_passes'] == repeats for row in checks)
        comparisons[harness] = comparison
    if not independent_gain:
        raise ValueError('Script A/B did not reproduce an improvement on an independent holdout check')
    if tree_hash(source) != record['source_hash'] or tree_hash(snapshot) != record['candidate_hash']:
        raise ValueError('Script A/B snapshots changed during evaluation')
    return comparisons


def publish_script_draft(config, candidate, settings, *, origin, promotion_guard=None, review_evidence=(), ab_inputs=None):
    """Apply one exact revision using the existing Learning approval and catalog gate."""
    from scripts.learning import approval_still_current, config_for, require_model_approval
    from scripts.compliance import require_standard, runner_hash
    from scripts.learning_automation import automation_approval
    from scripts.learning_candidates import _candidate_dir, _save_candidate, apply_candidate, load_candidate
    from scripts.learning_batch import approved_catalog_probe
    from scripts.learning_reflection import collision_roots
    from scripts.learning_worker import RUNNER_ENV, fingerprint, judge_revision, selected_files, source_identity, verify_revision_receipt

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

    requires_ab = policy.get('ab_before_apply') is not False
    ab_root = _candidate_dir(config['state'], record['id']) / 'script-ab'
    repeats, timeout = current_settings.get('repeats', 3), current_settings.get('timeout', 180)

    def script_ab_binding():
        return fingerprint({
            'origin': origin, 'skill': name, 'policy': current['fingerprint'],
            'approvals': [current.get('approval'), current.get('automation_inputs')],
            'source': record['source_hash'], 'candidate': record['candidate_hash'],
            'candidate_modes': record['candidate_modes'], 'harnesses': harnesses,
            'repeats': repeats, 'timeout': timeout,
            'runner_settings': {
                harness: {key: models.get(key, os.environ.get(env)) for key, env in RUNNER_ENV[harness].items()}
                for harness, models in harnesses.items()
            },
            'runners': {harness: runner_hash(harness) for harness in harnesses},
            'evaluator': digest(Path(__file__).with_name('learning_script_ab.py')),
        })

    def check_ab_receipt(revision):
        if not requires_ab:
            return
        receipt = revision.get('script_ab') or {}
        path = Path(receipt.get('report', ''))
        if (receipt.get('binding') != script_ab_binding() or receipt.get('status') != 'passed'
                or not path.is_absolute() or path.is_symlink() or ab_root.is_symlink()
                or not path.resolve().is_relative_to(ab_root.resolve())
                or not path.is_file() or digest(path) != receipt.get('report_hash')):
            raise ValueError('A successful text-only script A/B is required for this exact revision')

    if requires_ab and not record.get('script_ab'):
        if record['status'] in {'applying', 'applied_checked'}:
            raise ValueError('Interrupted script publication has no text-only A/B receipt')
        _static_checks(source, snapshot, record, current_settings)
        if ab_root.is_symlink():
            raise ValueError('Script A/B artifacts cannot be written through a symlink')
        ab_root.mkdir(mode=0o700, exist_ok=True)
        attempt = Path(tempfile.mkdtemp(prefix='attempt-', dir=ab_root))
        source_modes = tree_modes(source)
        ab_binding = script_ab_binding()

        def before_model():
            checked_policy()
            check_inputs = (ab_inputs or {}).get('before_model')
            if check_inputs is not None:
                check_inputs()

        before_model()
        comparisons = _qualify_ab(
            current, name, source, snapshot, record, attempt, harnesses, ab_inputs,
            repeats=repeats, timeout=timeout, before_model=before_model,
        )
        before_model()
        if tree_modes(source) != source_modes:
            raise ValueError('Source permissions changed during script A/B')
        report = attempt / 'report.json'
        write_recovery_record(report, {'binding': ab_binding, 'mode': 'text_only',
                                       'source_hash': record['source_hash'], 'candidate_hash': record['candidate_hash'],
                                       'repeats': repeats, 'comparisons': comparisons})
        record['script_ab'] = {'status': 'passed', 'binding': ab_binding, 'source_modes': source_modes,
                               'report': str(report), 'report_hash': digest(report)}
        record = _save_candidate(config['state'], record['id'], record, record['record_revision'])
    check_ab_receipt(record)

    def review(original, staged, revision, receipt):
        latest, approved_settings = checked_policy()
        check_ab_receipt(revision)
        if requires_ab and revision['script_ab']['source_modes'] != tree_modes(original):
            raise ValueError('Source permissions differ from the text-only script A/B baseline')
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
            check_inputs = (ab_inputs or {}).get('before_model')
            if requires_ab and check_inputs is not None:
                check_inputs()
            check_ab_receipt(record)
            yield

    return apply_candidate(candidate_id=record['id'], state_dir=config['state'], project_root=config['root'],
                           collision_roots=collision_roots(current), enrolled_source=source,
                           catalog_probe=approved_catalog_probe(current, harnesses, name), harness=next(iter(harnesses)),
                           promotion_guard=guard, revision_review=review, origin=origin, static_script_review=True)
