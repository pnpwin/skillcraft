"""Read a published candidate's sealed, ordinary A/B comparison for status."""

from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from statistics import mean

from scripts.harness import HARNESS_CHOICES, model_ref, runtime_harness
from scripts.utils import safe_id


_REPORT_LIMIT = 16 * 1024 * 1024
_BENCHMARK = 'benchmark.json'


def _is_hash(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def _publication_arms(record):
    if record['schema_version'] != 1 or record['status'] not in {'applied_verified', 'applied_checked'}:
        return None
    before, after = record['source_hash'], record['candidate_hash']
    source_eval, candidate_eval = record['source_eval_hash'], record['candidate_eval_hash']
    verification, publication, promotion = (record[key] for key in ('verification', 'publication', 'promotion'))
    if (not _is_hash(after) or not _is_hash(candidate_eval)
            or verification['trusted_pass'] is not True
            or verification['candidate_hash'] != after or verification['source_hash'] != before
            or publication['active'] is not True or publication['event_id'] != f"{record['id']}:{after}"
            or publication['name'] != record['name']
            or publication['before_hash'] != before or publication['after_hash'] != after
            or promotion['pending'] is not False
            or promotion['before_hash'] != before or promotion['after_hash'] != after):
        return None
    arms = {'with_skill': candidate_eval, 'without_skill': None}
    if (record['kind'] == 'revision' and _is_hash(before) and _is_hash(source_eval)
            and before != after and source_eval != candidate_eval):
        arms['previous_skill'] = source_eval
    elif record['kind'] != 'new' or before is not None or source_eval is not None:
        return None
    return arms


def _read_benchmark(state, verification):
    from scripts.learning import read_regular

    state = state.absolute()
    workspace = Path(verification['workspace'])
    if state.is_symlink() or workspace / _BENCHMARK != Path(verification['report']):
        return None, None
    canonical_state = state.resolve(strict=True)
    base = state if workspace.is_relative_to(state) else canonical_state
    relative = workspace.relative_to(base)
    if not relative.parts or '..' in relative.parts:
        return None, None
    # Keep every component below the state open while reading. No report
    # supplied path can redirect this read through a symlink.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as descriptors:
        directory = os.open(canonical_state, flags)
        descriptors.callback(os.close, directory)
        for part in relative.parts:
            directory = os.open(part, flags, dir_fd=directory)
            descriptors.callback(os.close, directory)
        snapshot = read_regular(_BENCHMARK, dir_fd=directory, max_bytes=_REPORT_LIMIT)
    if snapshot is None or sha256(snapshot[0]).hexdigest() != verification['report_hash']:
        return None, None
    return json.loads(snapshot[0]), canonical_state / relative


def _series(with_skill, baseline):
    active = mean(with_skill) if None not in with_skill else None
    original = mean(baseline) if None not in baseline else None
    paired = [after - before for after, before in zip(with_skill, baseline)
              if after is not None and before is not None]
    paired_mean = mean(paired) if paired else None
    return {'with_skill': active, 'baseline': original,
            'delta': paired_mean if len(paired) == len(with_skill) else None}, len(paired), paired_mean


def _matches_measurement(saved, count, value):
    if type(saved['n']) is not int or saved['n'] != count:
        return False
    if value is None:
        return saved['mean'] is None
    return type(saved['mean']) in {int, float} and saved['mean'] == value


def _profile(row, skill_id, harness):
    profile = row['profile']
    if profile['controlled'] is not True:
        raise ValueError('Uncontrolled executor profile')
    if harness != 'opencode' or row['configuration'] == 'without_skill':
        return profile
    # OpenCode adds the two permissions for the evaluated skill in the
    # attached arms. Compare the remaining experiment conditions.
    from scripts.runtime import rules

    permissions = list(profile['permissions'])
    for rule in rules(skill_id)[len(rules()):]:
        permissions.remove(rule)
    return {**profile, 'permissions': permissions}


def _complete_runs(report, metadata, arms, skill_id):
    cases = metadata['evals']
    repeats = metadata['repeats']
    rows = report['runs']
    if (type(repeats) is not int or repeats < 1 or not cases
            or len(cases) * repeats * len(arms) != len(rows)):
        return None
    case_ids = [safe_id(case['id']) for case in cases]
    if len(set(case_ids)) != len(case_ids):
        return None
    harness = metadata['harness']
    requested = metadata.get('requested_harness', harness)
    runtime = metadata['runtime']
    versions = metadata['runtime_versions']
    if (requested not in HARNESS_CHOICES or runtime_harness(requested) != harness
            or len(versions) != 1 or not isinstance(versions[0], str) or not versions[0]
            or runtime != {harness: versions[0]}):
        return None
    model = model_ref(metadata['model'], requested)
    fixtures = metadata['fixture_hashes']
    if set(fixtures) != set(case_ids):
        return None
    by_path = {row['run']: row for row in rows}
    run_ids = {row['run_id'] for row in rows if isinstance(row['run_id'], str) and row['run_id']}
    if len(by_path) != len(rows) or len(run_ids) != len(rows):
        return None
    first = rows[0]
    first_profile = _profile(first, skill_id, harness)
    ordered = {arm: [] for arm in arms}
    for case in case_ids:
        first_case = by_path[f'eval-{case}/with_skill/run-001']
        for repeat in range(1, repeats + 1):
            for arm in arms:
                row = by_path[f'eval-{case}/{arm}/run-{repeat:03d}']
                rate, tokens = row['pass_rate'], row['tokens']
                if (row['configuration'] != arm or row['included'] is not True
                        or row['status'] != 'completed' or row['grading_status'] != 'completed'
                        or row['quality_complete'] is not True or not row['grading_attempt_id']
                        or row['harness'] != harness or row['model'] != model or row['fixtures'] != fixtures[case]
                        or not _is_hash(row['runner_hash']) or row['runner_hash'] != first['runner_hash']
                        or not row['agent'] or row['agent'] != first['agent']
                        or row.get('response_models') != first.get('response_models')
                        or _profile(row, skill_id, harness) != first_profile
                        or not _is_hash(row['grading_signature']) or not _is_hash(row['rubric_hash'])
                        or row['grading_signature'] != first_case['grading_signature']
                        or row['rubric_hash'] != first_case['rubric_hash']
                        or type(rate) not in {int, float} or not 0 <= rate <= 1
                        or (tokens is not None and (type(tokens) is not int or tokens < 0))):
                    return None
                ordered[arm].append(row)
    return ordered


def _comparisons(report, ordered):
    result = {}
    with_skill = ordered['with_skill']
    for arm, baseline in ordered.items():
        if arm == 'with_skill':
            continue
        saved = report['deltas'][arm]
        if saved['excluded_pairs'] != []:
            return None
        values = {'pairs': len(with_skill)}
        for metric in ('pass_rate', 'tokens'):
            value, count, delta = _series([row[metric] for row in with_skill],
                                          [row[metric] for row in baseline])
            if not _matches_measurement(saved[f'paired_{metric}'], count, delta):
                return None
            values[metric] = value
        # Ordinary benchmark rows persist executor token usage and quality.
        # They do not persist executor tool-call counts.
        values['tool_calls'] = dict.fromkeys(('with_skill', 'baseline', 'delta'))
        result[arm] = values
    return result


def publication_comparison(state: Path, record: dict) -> dict | None:
    """Return per-arm and paired mean metrics for the complete verification cohort."""
    try:
        arms = _publication_arms(record)
        if not arms:
            return None
        verification = record['verification']
        report, workspace = _read_benchmark(state, verification)
        if (not report or report['schema_version'] != 1 or report['errors'] != 0
                or report['validation_errors'] != [] or report['missing_runs'] != []
                or report['grading_selection'] is not None):
            return None
        metadata, provenance = report['metadata'], report['provenance']
        skill_id = safe_id(record['name'])
        if (metadata['schema_version'] != 1 or metadata['kind'] != 'quality' or 'phase' in metadata
                or metadata['skill_id'] != skill_id or metadata['candidate_hash'] != arms['with_skill']
                or metadata['controlled_requested'] is not True or metadata['controlled'] is not True
                or metadata['environment_consistent'] is not True or metadata['profile_hash'] is not None
                or metadata['configurations'] != {arm: {'role': arm, 'snapshot_hash': digest}
                                                  for arm, digest in arms.items()}
                or provenance['composition'] != 'all planned runs'
                or provenance['source_workspace'] != str(workspace)
                or any(provenance.get(key) != metadata.get(key) for key in
                       ('candidate_hash', 'profile_hash', 'judge_profile_hash', 'fixture_hashes'))):
            return None
        runs = _complete_runs(report, metadata, arms, skill_id)
        comparisons = _comparisons(report, runs) if runs else None
        if comparisons:
            # Periodic promotion evaluates train and holdout together. For
            # ordinary verification the receipt does not establish a split.
            scope = ('mixed_training_holdout' if verification.get('reason') == 'periodic_independent_gain'
                     else 'verification_cases')
            return {'basis': 'publication_verification', 'dataset_scope': scope,
                    'harness': metadata.get('requested_harness', metadata['harness']), 'comparisons': comparisons}
    except (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError, RecursionError):
        return None
    return None
