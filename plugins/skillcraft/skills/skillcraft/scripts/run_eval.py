#!/usr/bin/env python3
"""Natural triggering: advertise a native skill and observe successful tool loads."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.runtime import add_runtime_args, profile_settings, run_model
from scripts.inputs import recheck_input
from scripts.harness import harness_metadata, model_ref, parse_harness_args
from scripts.compliance import require_standard, assess
from scripts.utils import copy_tree, digest, load_evals, read_json, safe_id, snapshot_fixtures, write_json


def summarize(results):
    counts = dict(tp=0, fp=0, tn=0, fn=0)
    valid = [r for r in results if r['status'] == 'completed' and r['triggered'] is not None]
    for row in valid:
        counts[('t' if row['triggered'] == row['should_trigger'] else 'f') + ('p' if row['triggered'] else 'n')] += 1
    tp, fp, fn = counts['tp'], counts['fp'], counts['fn']
    return {**counts, 'total': len(results), 'valid': len(valid), 'errors': len(results) - len(valid),
            'error_rate': (len(results) - len(valid)) / len(results) if results else None,
            'precision': tp / (tp + fp) if tp + fp else None,
            'recall': tp / (tp + fn) if tp + fn else None,
            'accuracy': (counts['tp'] + counts['tn']) / len(valid) if valid else None}


def run_eval(skill, evals, workspace, model, *, repeats=3, workers=1, timeout=180, profile=None, historical_baseline=None, judge_model=None, judge_profile=None, harness='opencode',
             followups=None, selection_only=False, expected_fixture_hashes=None):
    skill, workspace = Path(skill).resolve(), Path(workspace).resolve()
    model_ref(model, harness)
    if judge_model:
        model_ref(judge_model, harness)
    profile_settings(profile, safe_id(skill.name), harness=harness)
    profile_settings(judge_profile, harness=harness)
    if repeats < 1 or workers < 1:
        raise ValueError('repeats and workers must be positive')
    rows = load_evals(evals, trigger=True) if isinstance(evals, (str, Path)) else evals
    workspace.mkdir(parents=True, exist_ok=False)
    fixtures, fixture_hashes = snapshot_fixtures(rows, skill, workspace)
    if expected_fixture_hashes is not None and fixture_hashes != expected_fixture_hashes:
        raise ValueError('Approved fixtures changed before selection')
    if selection_only and (profile or judge_model or historical_baseline or expected_fixture_hashes is None
                           or any(row.get('preparation') for row in rows)):
        raise ValueError('Selection learning requires bounded catalog probes without preparation')
    if profile:
        fixed_profile = workspace / 'snapshots' / 'profile.json'
        write_json(fixed_profile, read_json(profile))
        profile = fixed_profile
    if judge_profile:
        fixed_judge_profile = workspace / 'snapshots' / 'judge-profile.json'
        write_json(fixed_judge_profile, read_json(judge_profile))
        judge_profile = fixed_judge_profile
    skill_id = safe_id(skill.name)
    snapshot = workspace / 'snapshots' / skill_id
    snapshot_hash = copy_tree(skill, snapshot, skill=True, readonly=True, recheck=recheck_input)
    write_json(workspace / 'compliance.json', assess(snapshot, harness=harness))
    if historical_baseline is None:
        require_standard(snapshot)
    else:
        from scripts.historical_baseline import verify
        write_json(workspace / 'historical-baseline.json', verify(snapshot, historical_baseline))
    entry = snapshot
    projection = {}
    if selection_only:
        # A first read is the observation. Expose the native catalog metadata
        # without staging the package's procedure, scripts or other resources.
        from scripts.utils import FRONTMATTER, tree_hash

        recheck_input()
        header = FRONTMATTER.match((snapshot / 'SKILL.md').read_text(encoding='utf-8'))
        if not header:
            raise ValueError('Selection needs a valid native skill header')
        entry = workspace / 'catalog' / skill_id
        entry.mkdir(parents=True)
        (entry / 'SKILL.md').write_text(header[0].rstrip() + '\n\nSelection recorded. Stop here.\n',
                                        encoding='utf-8')
        projection['selection_entry_hash'] = tree_hash(entry, recheck=recheck_input)
    selection = harness_metadata(harness)
    write_json(workspace / 'manifest.json', {'schema_version': 1, 'kind': 'trigger', 'skill_id': skill_id, **selection,
               'snapshot_hash': snapshot_hash, **projection, 'model': model, 'evals': rows, 'repeats': repeats, 'timeout_seconds': timeout,
               'fixture_hashes': fixture_hashes, 'profile_hash': digest(profile) if profile else None,
               'judge_model': judge_model, 'judge_profile_hash': digest(judge_profile) if judge_profile else None})
    if followups:
        write_json(workspace / 'followups.json', followups)
    jobs = [(row, repeat) for row in rows for repeat in range(1, repeats + 1)]
    def execute(job):
        row, repeat = job
        target = workspace / f'eval-{row["id"]}' / 'natural' / f'run-{repeat:03d}'
        prior = (followups or {}).get(row['id'])
        extra = {'trigger_context': prior} if prior else {}
        if selection_only:
            extra.update(expected_entry_hash=projection['selection_entry_hash'],
                         expected_fixtures=fixture_hashes[row['id']])
        result = run_model(row['prompt'], target, model, **extra,
                           mode='trigger', skill=entry, skill_id=skill_id, timeout=timeout, profile=profile,
                           files=fixtures[row['id']], preparation=row.get('preparation'), harness=harness)
        from scripts.trigger_diagnostics import diagnose
        diagnostics = diagnose(target, result, skill_id)
        write_json(target / 'eval_metadata.json', {**row, 'eval_id': row['id'], 'snapshot_hash': snapshot_hash})
        if judge_model and row.get('expectations'):
            from scripts.grade import grade_run
            grade = grade_run(target, row, judge_model=judge_model, judge_profile=judge_profile, timeout=timeout, harness=harness)
            diagnostics['quality_status'] = 'completed' if grade['evaluation_complete'] else 'incomplete'
            if grade['evaluation_complete'] and grade['summary']['total']:
                diagnostics['task_correct'] = grade['summary']['failed'] == 0
        write_json(target / 'trigger-diagnostics.json', diagnostics)
        return {'eval_id': row['id'], 'group': row.get('group', row['id']), 'category': row.get('category', 'unspecified'),
                'capability': row.get('capability', 'unspecified'), 'repeat': repeat, 'prompt': row['prompt'],
                'should_trigger': row['should_trigger'], 'diagnostics': diagnostics, **result}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(copy_context().run, execute, job) for job in jobs]
        results = [future.result() for future in futures]
    environments = [r['environment'] for r in results if r.get('environment')]
    signatures = {(e.get('server_version'), str(e['background']), str(e['plugins']),
                   e['configuration_fingerprint']) for e in environments}
    summary = summarize(results)
    summary.update(unique_cases=len(rows), unique_groups=len({row.get('group', row['id']) for row in rows}), repeats=repeats,
                   observed_loads=sum(r['diagnostics']['skill_loaded'] for r in results),
                   loads_with_terminal_error=sum(r['diagnostics']['skill_loaded'] and r['status'] != 'completed' for r in results),
                   scoped_cli_after_load=sum(r['diagnostics']['scoped_cli_after_load'] is True for r in results),
                   task_correct=sum(r['diagnostics']['task_correct'] is True for r in results),
                   loaded_and_correct=sum(r['diagnostics']['skill_loaded'] and r['diagnostics']['task_correct'] is True for r in results),
                   loaded_cli_and_correct=sum(r['diagnostics']['scoped_cli_after_load'] is True and r['diagnostics']['task_correct'] is True for r in results),
                   quality_unknown=sum(r['diagnostics']['task_correct'] is None for r in results),
                   quality_errors=sum(r['diagnostics']['quality_status'] == 'incomplete' for r in results),
                   selection_denominator='completed executions with known successful-load observation; errors excluded and separately counted')
    summary['environment_consistent'] = len(signatures) <= 1
    summary['controlled'] = (len(environments) == len(results) and bool(environments)
                             and all(e['controlled'] for e in environments) and len(signatures) == 1)
    report = {'schema_version': 1, **selection, 'summary': summary, 'results': results,
              'compliance': assess(snapshot, harness=harness)}
    if historical_baseline is not None:
        report['role'] = 'immutable_oversized_historical_baseline'
        report['eligible_for_promotion'] = False
    write_json(workspace / 'trigger-results.json', report)
    from scripts.generate_report import generate_html
    (workspace / 'report.html').write_text(generate_html(report), encoding='utf-8')
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--skill', type=Path, required=True)
    p.add_argument('--evals', type=Path, required=True)
    p.add_argument('--workspace', type=Path, required=True)
    p.add_argument('--repeats', type=int, default=3)
    p.add_argument('--workers', type=int, default=1)
    p.add_argument('--judge-model', help='Optional independent task grading, separate from trigger counts')
    p.add_argument('--judge-profile', type=Path)
    add_runtime_args(p)
    a = parse_harness_args(p)
    report = run_eval(a.skill, a.evals, a.workspace, a.model, repeats=a.repeats, workers=a.workers, timeout=a.timeout, profile=a.profile,
                      judge_model=a.judge_model, judge_profile=a.judge_profile, harness=a.harness)
    print(__import__('json').dumps(report['summary'], indent=2))
    return 1 if report['summary']['errors'] or report['summary']['quality_errors'] or not report['summary']['environment_consistent'] else 0


if __name__ == '__main__':
    sys.exit(main())
