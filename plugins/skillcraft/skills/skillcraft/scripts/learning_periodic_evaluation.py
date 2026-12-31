"""Approved inputs and sealed A/B results for periodic Learning."""
from hashlib import sha256
from pathlib import Path

from scripts.inputs import input_specs, recheck_input, serial_inputs
from scripts.learning import dataset_snapshot, local_path
from scripts.learning_candidates import _check_matrix, _evaluation_hash, render_quality_review
from scripts.learning_dispatch import validation_workspace
from scripts.learning_reflection import approved_cases, independent_checks
from scripts.learning_resources import _attempts, _eval_attempts, _summary
from scripts.learning_scheduler_registry import Inspection
from scripts.learning_worker import approved_runner, families
from scripts.run_quality_eval import run_quality
from scripts.runtime import require_model_consent
from scripts.utils import digest, read_json, snapshot_fixtures, write_json


def review_inputs(config, db, name, live, version, directory):
    """Use only the dataset and fixture bytes explicitly approved for this skill."""
    recheck = db.check if isinstance(db, Inspection) else None
    identity = {'name': name, 'source_path': str(live), 'source_hash': version}
    approved, fixture_root = approved_cases(config, name, identity, require_editable_body=False, recheck=recheck)
    if not approved:
        raise ValueError('Approve train and independent holdout cases for this skill')
    root = config['root'].resolve()
    splits, expected_hashes = {}, {}
    for split in ('train', 'holdout'):
        approval = approved[split]
        if recheck is not None:
            recheck()
        contents, cases = dataset_snapshot(local_path(root, approval['path']))
        if sha256(contents).hexdigest() != approval['sha256']:
            raise ValueError('Approved dataset changed; re-enable Learning')
        splits[split] = cases
        for row in cases:
            if recheck is not None and row.get('files'):
                recheck()
            specs = input_specs(row.get('files', []), fixture_root)
            expected = expected_hashes[row['id']] = {}
            for spec in specs:
                source = Path(spec['source']).resolve(strict=True)
                if not source.is_relative_to(root) or (split == 'holdout' and source.is_relative_to(live)):
                    raise ValueError('Evaluation fixture is outside the approved inputs')
                relative = source.relative_to(root).as_posix()
                expected_digest = approval['fixtures'].get(
                    (row['id'], spec['destination'], relative) if fixture_root != root else relative)
                if recheck is not None:
                    recheck()
                if not expected_digest or digest(source) != expected_digest:
                    raise ValueError('Approved fixture changed; re-enable Learning')
                expected[spec['destination']] = expected_digest
            row['files'] = serial_inputs(specs)
    train, holdout = splits['train'], splits['holdout']
    if (not train or not holdout or {row['id'] for row in train} & {row['id'] for row in holdout}
            or families(train) & families(holdout)):
        raise ValueError('Periodic review requires independent train and holdout cases')
    reason = independent_checks(db, identity, [], splits)
    if reason:
        raise ValueError(reason)
    for row in train + holdout:
        if ('session_fixture_hashes' in row and row['session_fixture_hashes'] != expected_hashes[row['id']]):
            raise ValueError('Approved fixture differs from an inherited protected case')
    frozen, actual = snapshot_fixtures(train + holdout, root, directory, recheck=recheck)
    if actual != expected_hashes:
        raise ValueError('Evaluation inputs changed while taking their snapshot')
    for row in train + holdout:
        row['files'] = serial_inputs(frozen[row['id']])
        if row.get('protect'):
            row['session_fixture_hashes'] = actual[row['id']]
    return splits, expected_hashes


def evaluate(config, name, current, previous, cases, evals, workspace, harness, models, *, repeats, timeout,
             before_model=None):
    """Open or reuse a completed quality workspace, then verify every pair."""
    expected_arms = {'with_skill': _evaluation_hash(current, recheck=recheck_input), 'without_skill': None}
    if previous:
        expected_arms['previous_skill'] = _evaluation_hash(previous, recheck=recheck_input)
    if workspace.exists():
        manifest = workspace / 'review-result.json'
        if not manifest.is_file():
            raise ValueError('Prior model stage was interrupted; retry in the next window')
        saved = read_json(manifest)
        if saved['report_hash'] != digest(workspace / 'benchmark.json'):
            raise ValueError('Saved evaluation report changed')
        report = read_json(workspace / 'benchmark.json')
    else:
        require_model_consent()
        if before_model:
            before_model()
        with approved_runner(config, harness, models, skill_name=name), validation_workspace(workspace, audit=True):
            report = run_quality(current, evals, workspace, models['model'], previous=previous, repeats=repeats,
                                 timeout=timeout, judge_model=models.get('judge_model'), harness=harness)
        if (workspace / 'benchmark.json').is_file():
            write_json(workspace / 'review-result.json', {'report_hash': digest(workspace / 'benchmark.json')})
    metadata = report.get('metadata') or {}
    configurations = metadata.get('configurations') or {}
    actual_arms = {arm: value.get('snapshot_hash') for arm, value in configurations.items()}
    protected = {case['id'] for case in cases if case.get('protect')}
    complete = (not report.get('errors') and not report.get('validation_errors')
                and metadata.get('controlled_requested') is True and metadata.get('environment_consistent') is True
                and actual_arms == expected_arms and metadata.get('repeats') == repeats
                and {row['id'] for row in metadata.get('evals', [])} == {case['id'] for case in cases})
    runs = [row for row in report.get('runs', []) if row.get('included', True)]
    complete = (complete and len(runs) == len(cases) * repeats * len(expected_arms)
                and all(row.get('status') == 'completed' and row.get('quality_complete') for row in runs))
    comparisons = {}
    deltas = report.get('deltas', {})
    for baseline in sorted(expected_arms.keys() - {'with_skill'}):
        delta = deltas.get(baseline, {})
        pair_count = delta.get('paired_pass_rate', {}).get('n', 0)
        matrix, error = _check_matrix(report, workspace, baseline)
        if (error or delta.get('excluded_pairs') or pair_count != repeats * len(cases)
                or {key[0] for key in matrix} != {case['id'] for case in cases}):
            complete = False
        outcomes = []
        for (case_id, check), values in sorted(matrix.items()):
            old, new = values[baseline], values['with_skill']
            outcomes.append({'case_id': case_id, 'check': check, 'baseline_passes': sum(old),
                             'active_passes': sum(new), 'deterministic': all(values['deterministic']),
                             'protected': case_id in protected})
        comparisons[baseline] = {'paired': pair_count, 'expected': repeats * len(cases), 'checks': outcomes}
    try:
        html = str(render_quality_review(workspace))
    except (OSError, ValueError, RuntimeError):
        html = None
    benchmark = workspace / 'benchmark.json'
    return {'harness': harness, 'model': models['model'], 'judge_model': models.get('judge_model'),
            'complete': bool(complete and html), 'html': html, 'report': str(workspace / 'benchmark.json'),
            'report_hash': digest(benchmark) if benchmark.is_file() else None,
            'comparisons': comparisons, 'resources': _summary(list(_eval_attempts(workspace, config['state'], harness)))}


def evaluate_static(config, name, versions, cases, workspace, harness, models, *, repeats, timeout,
                    fixture_base, before_model=None, expected_fixture_hashes=None):
    """Adapt the static script evaluator to the periodic review result contract."""
    from scripts.learning_script_ab import evaluate_static_pair

    workspace = Path(workspace)
    manifest = workspace / 'review-result.json'
    if workspace.exists():
        return saved_static(config, workspace, harness, models)
    with validation_workspace(workspace, audit=True):
        result = evaluate_static_pair(config, name, versions, cases, workspace, harness, models,
                                      repeats=repeats, timeout=timeout, fixture_base=fixture_base,
                                      before_model=before_model, expected_fixture_hashes=expected_fixture_hashes)
    return _static_result(config, workspace, harness, models, result, manifest)


def saved_static(config, workspace, harness, models):
    """Read an existing result without opening a new evaluation workspace."""
    manifest = workspace / 'review-result.json'
    if not manifest.is_file():
        raise ValueError('Prior static evaluation was interrupted; retry in the next window')
    saved = read_json(manifest)
    report = Path(saved['report']).resolve(strict=True)
    if (not report.is_relative_to(config['state'] / 'periodic-reviews')
            or digest(report) != saved['report_hash']):
        raise ValueError('Saved static evaluation report changed')
    raw = read_json(report)
    result = {'complete': raw.get('complete'), 'comparisons': raw.get('comparisons', {}),
              'report': str(report), 'report_hash': saved['report_hash'],
              'harness': harness, 'model': models['model']}
    return _static_result(config, workspace, harness, models, result, None)


def _static_result(config, workspace, harness, models, result, manifest):
    report = Path(result.get('report') or (workspace / 'report.json'))
    if not report.is_file():
        report = workspace / 'report.json'
    samples = []
    runs = workspace / 'runs'
    if runs.is_dir():
        for marker in runs.rglob('run.json'):
            samples.extend(_attempts(marker.parent, config['state'], 'main_ab', harness))
    report_hash = digest(report) if report.is_file() else None
    if report_hash and manifest is not None and not manifest.is_file():
        write_json(manifest, {'report': str(report), 'report_hash': report_hash})
    return {'harness': result.get('harness', harness), 'model': result.get('model', models['model']),
            'judge_model': None, 'complete': bool(result.get('complete')), 'html': None,
            'report': str(report), 'report_hash': report_hash,
            'comparisons': result.get('comparisons', {}), 'resources': _summary(samples)}
