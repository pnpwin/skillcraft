"""Periodic local library recommendations and opt-in redundant-package archival."""

from collections import Counter, defaultdict
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import mkdtemp
import time

from scripts import learning_curator as curator
from scripts.learning import sanitize
from scripts.learning_automation import permits
from scripts.learning_journal import _digest
from scripts.learning_merge_evaluation import MergeEvaluation, approved_skill_files, require_independent_plans
from scripts.learning_metadata import PROVENANCE
from scripts.learning_outcomes import checked_instruction, continuous_controls, status as outcome_status
from scripts.learning_promotion import tree_modes
from scripts.utils import digest, frontmatter


def _content(root, item):
    path = curator._inside_no_links(root, Path(item['source']))
    info, body = frontmatter(curator._inside_no_links(root, path / 'SKILL.md'), required=True)
    words = set(re.findall(r'[^\W_]{3,}', body.casefold()))
    sections = {paragraph.strip() for paragraph in re.split(r'\n[ \t]*\n', body)
                if len(paragraph.split()) >= 12}
    return path, info, body.strip(), words, sections


def _activation_metadata(info):
    result = {key: value for key, value in info.items() if key != 'name'}
    metadata = result.get('metadata')
    if isinstance(metadata, dict) and metadata.get('provenance') == PROVENANCE:
        metadata = {key: value for key, value in metadata.items()
                    if key not in {'created_at', 'updated_at', 'provenance'}}
        if metadata:
            result['metadata'] = metadata
        else:
            result.pop('metadata')
    return result


def _relationships(root, inventory, semantic):
    entries = []
    for item in inventory:
        try:
            entries.append((item, _content(root, item)))
        except (OSError, ValueError):
            item['usage_reasons'].append('package_content_unavailable')
    for index, (left, content_left) in enumerate(entries):
        for right, content_right in entries[index + 1:]:
            path_left, info_left, body_left, words_left, paragraphs_left = content_left
            path_right, info_right, body_right, words_right, paragraphs_right = content_right
            exact = bool(body_left and body_left == body_right)
            if left['name'] == right['name']:
                relation = 'same_catalog_name'
            elif exact:
                relation = 'identical_procedure'
            elif body_left and body_right and (
                    body_right.startswith(body_left + '\n\n## ') or body_left.startswith(body_right + '\n\n## ')):
                # Preserve direction. Only the complete shorter procedure can be retired.
                relation = 'covered_procedure'
            else:
                if not semantic:
                    continue
                common, smaller = len(words_left & words_right), min(len(words_left), len(words_right))
                if common >= 12 and common / smaller >= .8:
                    relation = 'overlapping_procedures'
                elif paragraphs_left & paragraphs_right:
                    relation = 'shared_instructions'
                else:
                    continue
            equivalent = False
            if (relation in {'identical_procedure', 'covered_procedure'}
                    and left['selected_for_learning'] and right['selected_for_learning']):
                # Activation metadata and supporting resources must also match for archival.
                if (_activation_metadata(info_left) == _activation_metadata(info_right)
                        and 'package_identity_unavailable' not in left['archive_blockers']
                        and 'package_identity_unavailable' not in right['archive_blockers']):
                    same_mode = (path_left / 'SKILL.md').stat().st_mode == (path_right / 'SKILL.md').stat().st_mode
                    equivalent = (same_mode and _supporting_files(path_left) == _supporting_files(path_right))
            if relation == 'covered_procedure' and len(body_right) < len(body_left):
                yield right, left, relation, equivalent
            else:
                yield left, right, relation, equivalent


def _supporting_files(package):
    return {path.relative_to(package).as_posix(): (digest(path), path.stat().st_mode & 0o777)
            for path in package.rglob('*') if path.is_file() and path != package / 'SKILL.md'}


def _policy_allows_archive(config):
    policy = continuous_controls(config)
    automation = config['automation']
    days = policy.get('archive_unused_after_days')
    review = automation.get('periodic_review') or {}
    return bool(policy.get('curator') and type(days) is int and days >= 1
                and config.get('scope') == 'project' and config.get('continuous_v1')
                and automation.get('improve') and automation.get('auto_apply')
                and review.get('enabled', True) and review.get('mode') == 'improve'
                and all(permits(config, key) and config.get('learning_permissions', {}).get(key, True)
                        and automation.get('permissions', {}).get(key, True)
                        for key in ('capture', 'background', 'comparison', 'publication')))


def _problem_history(db, config):
    """Only carry decisions for the same canonical source and current version into Curator."""
    from scripts.learning_problems import status

    decisions = defaultdict(list)
    history = status(db, config)
    for problem in history['problems']:
        source = problem['source_id']
        if problem['state'] in ('monitoring', 'confirmed'):
            decisions[source, problem['version']].append({
                k: problem[k] for k in ('problem_id', 'version', 'state', 'improve', 'recurrence') if k in problem})
        repair = problem.get('repair')
        if repair and repair['status'] != 'superseded':
            decisions[source, repair['version']].append({
                'problem_id': problem['problem_id'], 'version': repair['version'],
                'state': repair['status'], 'publication_id': repair['publication_id']})
    return history['status'], decisions


def _observations(db, config, now):
    """Raw use can veto a move. Only an attributed, dated first pass supports one."""
    from scripts.learning_outcomes import _publication_summary

    status, problems = _problem_history(db, config)
    if status != 'ok':
        return {'status': status}, problems, {}, set(), {}
    versions, measured, _ = _publication_summary(db, config, include_evidence=True)
    passes = {}
    for key, tasks in measured.items():
        dates = {a['attempt_id']: a['started_at_ms']
                 for task in tasks.values() if not task['bad'] and task['family']
                 for a, b in task['receipts'] if a is b and a['verified'] and a['ordinal'] == 1
                 and a['started_at_ms'] is not None and a['finished_at_ms'] is not None
                 and a['started_at_ms'] <= a['finished_at_ms'] <= now * 1000}
        if dates:
            passes[key] = dates
            versions[key]['last_checked_first_pass_ms'] = max(dates.values())
    # Include partial reads and older versions, even when the message binding
    # alone cannot attribute a result or the evidence has already been consumed.
    used = {r[0] for r in db.execute('SELECT skill FROM outcome_reads UNION SELECT skill FROM evidence')}
    count = sum(row['loaded_turns'] for row in versions.values())
    observation = {'status': 'observed' if count else 'unobserved', 'bound_loads': count}
    return observation, problems, versions, used, passes


def _archive_blockers(item, replacement, days, now, restored, db, passes, instruction):
    blockers = list(item['archive_blockers'])
    current = next((record for record in item['provenance']
                    if record['candidate_id'] in record['lineage_candidate_ids'][-1:]), {})
    version = item['version']
    if (not current.get('snapshot_verified') or current.get('candidate_hash') != version
            or any(record['automatic_confirmed_ms'] is None for record in item['provenance']
                   if record['candidate_id'] in current.get('lineage_candidate_ids', ()))
            or current.get('candidate_modes') != item.get('modes')):
        blockers.append('no_catalog_verified_automatic_lineage_for_current_version')
    stamp = current.get('automatic_confirmed_ms')
    if stamp is None or now * 1000 - stamp < days * 86400000:
        blockers.append('current_version_has_not_completed_archive_observation_window')
    if item['loaded_turns_all_versions'] or item['usage'].get('evidence_count') or item['recorded_use']:
        blockers.append('observed_skill_use')
    if not replacement['checked_outcome'].get('independently_checked_first_pass'):
        blockers.append('replacement_has_no_independent_first_pass_result')
    elif stamp is None or replacement['checked_outcome'].get('last_checked_first_pass_ms', 0) <= stamp:
        blockers.append('no_checked_replacement_use_after_publication')
    elif instruction is not None:
        key = replacement['name'], replacement['version']
        if not checked_instruction(db, *key, instruction, passes.get(key), stamp):
            blockers.append('no_checked_use_of_the_covered_procedure')
    for role in (item, replacement):
        if 'competing_catalog_name' in role['usage_reasons']:
            blockers.append('competing_catalog_name')
        if any(p['state'] != 'observed' for p in role['problems']):
            blockers.append('unresolved_problem_or_repair')
        if role['changes_disabled']:
            blockers.append('skill_automatic_changes_disabled')
    if (item['source'], version) in restored:
        blockers.append('owner_restored_this_version')
    return blockers


def _approved_input_directories(config):
    """Keep approved datasets and fixtures at their original project paths."""
    paths = set()
    for splits in (config.get('automation_inputs') or {}).get('cases', {}).values():
        for case in splits.values():
            paths.add(case['path'])
            paths.update(case.get('fixtures', {}))
    for entry in (config.get('approval') or {}).values():
        paths.update(record['path'] for record in approved_skill_files(entry))
    return {parent for path in paths for parent in Path(path).parents}


def _inventory(config, db, now, *, moved=None):
    root, state = config['root'], config['state']
    report = curator.report(root=root, state_dir=state)
    if moved is not None:
        # The approved package is temporarily absent from the live catalog.
        # Its bytes and modes are checked in archive() before finalization.
        if any(row['source'] == moved['source'] for row in report['inventory']):
            raise ValueError('Curator source reappeared during catalog verification')
        moved = dict(moved, archive_blockers=list(moved['archive_blockers']))
        report['inventory'].append(moved)
    observation, problems, checked, used, passes = _observations(db, config, now)
    report['observation'] = observation
    names = Counter(r['name'] for r in report['inventory'])
    stats = outcome_status(db, config)
    versions = {(item['name'], item['version']): item for item in stats.get('versions', [])}
    loads = Counter()
    for (name, _), row in versions.items():
        loads[name] += row['loaded_turns']
    recommendations = []
    report['automatic_archives'] = []
    report['merge_evaluations'] = []
    report['consolidations'] = []
    report['policy']['automatic_archival'] = _policy_allows_archive(config) and observation['status'] == 'observed'
    report['observed_turns'] = stats.get('observed_turns', 0)
    report['recommendations'] = recommendations
    inputs = _approved_input_directories(config)
    for item in report['inventory']:
        settings = config.get('skills', {}).get(item['name'], {})
        item['selected_for_learning'] = (item['selected_for_learning']
                                         and settings.get('source') == item['source']
                                         and 'linked_target' not in settings
                                         and item['name'] not in config.get('excluded_skills', ()))
        if item is not moved:
            try:
                live = curator._inside_no_links(root, Path(item['source']))
                item['version'] = curator._package_hash(live)
                item['modes'] = tree_modes(live)
            except (OSError, ValueError):
                item['archive_blockers'].append('package_identity_unavailable')
        key = item['name'], item['version']
        source = _digest(str(root / item['source']))
        outcome = versions.get(key, {})
        item.update(outcome=outcome, loaded_turns_all_versions=loads[item['name']],
                    recorded_use=item['name'] in used, changes_disabled=settings.get('auto_apply') is False,
                    problems=problems.get((source, item['version']), []),
                    checked_outcome=checked.get(key, {}) if item['selected_for_learning'] else {})
        reasons = []
        if not item['selected_for_learning']:
            reasons.append('outside_learning_selection')
        elif observation['status'] != 'observed':
            reasons.append('no_completed_turn_coverage')
        elif not item['checked_outcome'].get('loaded_turns'):
            reasons.append('use_on_other_or_unresolved_version' if item['recorded_use']
                           or item['loaded_turns_all_versions'] else 'no_version_bound_loads_observed')
        elif not item['checked_outcome'].get('measured_tasks'):
            reasons.append('loaded_without_checked_or_reviewed_result')
        if names[item['name']] > 1:
            reasons.append('competing_catalog_name')
        if any(p['state'] == 'awaiting_use' for p in item['problems']):
            reasons.append('repair_awaiting_independent_use')
        if (outcome.get('failures') or outcome.get('corrections')
                or any(p['state'] in ('monitoring', 'confirmed', 'recurring') for p in item['problems'])):
            reasons.append('inspect_version_bound_failures_or_corrections')
            recommendations.append({'action': 'review_instructions', 'sources': [item['source']],
                                    'reason': reasons[-1]})
        if settings.get('protect_from_archive') is True and 'protected_from_archive' not in item['archive_blockers']:
            item['archive_eligible'] = False
            item['archive_blockers'].append('protected_from_archive')
        if Path(item['source']) in inputs and 'contains_approved_evaluation_input' not in item['archive_blockers']:
            item['archive_eligible'] = False
            item['archive_blockers'].append('contains_approved_evaluation_input')
        item['usage_reasons'] = reasons
    return report, passes


def maintain(config, db, *, guard, now=None, directory=None):
    """Run one Curator pass under the caller's existing periodic worker lock."""
    root, state = config['root'], config['state']
    policy = continuous_controls(config)
    if not policy.get('curator'):
        return {'status': 'disabled', 'inventory': [], 'recommendations': [], 'automatic_archives': [],
                'merge_evaluations': [], 'consolidations': [], 'policy': {'automatic_archival': False}}
    days = policy.get('archive_unused_after_days')
    now = time.time() if now is None else now
    report, passes = _inventory(config, db, now)
    recommendations, eligible = report['recommendations'], defaultdict(list)
    # A restore can move the package back just before the manifest write is
    # interrupted. Its exact source and hash are already protected on return.
    restored = {(entry['source'], entry['sha256']) for entry in report['archives']
                if entry.get('status') in ('restored', 'archived', 'prepared')}
    for left, right, reason, equivalent in _relationships(root, report['inventory'],
                                                          policy.get('semantic_grouping', True)):
        sources = [left['source'], right['source']]
        if reason == 'same_catalog_name':
            action = 'investigate_catalog_collision'
        else:
            action = 'consider_reference' if reason == 'shared_instructions' else 'consider_merge'
        recommendations.append({'action': action, 'sources': sources, 'reason': reason})
        if reason == 'overlapping_procedures':
            recommendations.append({'action': 'consider_reference', 'sources': sources, 'reason': reason})
        if not (report['policy']['automatic_archival'] and equivalent):
            continue
        if reason == 'covered_procedure':
            if not policy.get('merge_covered_skills'):
                continue
            directions = [(left, right)]
        else:
            directions = [(left, right), (right, left)]
        for item, replacement in directions:
            instruction = _content(root, item)[2] if reason == 'covered_procedure' else None
            blockers = _archive_blockers(item, replacement, days, now, restored, db, passes, instruction)
            if blockers:
                item.setdefault('automatic_archive_blockers', {})[replacement['source']] = blockers
            else:
                eligible[item['source']].append((item, replacement, reason))

    if not eligible:
        return report
    # Quality and selection must refer to the same physical workspace even
    # when an ancestor of the Learning state is a link.
    parent = (directory or state / 'periodic-reviews') / 'curator'
    if parent.is_relative_to(state):
        parent = parent.relative_to(state)
    parent = curator._inside_no_links(curator._root(state), parent, exists=False)
    parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    retained, retired = set(), set()
    for source, choices in eligible.items():
        if source in retained or source in retired:
            continue
        options = [choice for choice in choices if choice[1]['source'] not in retired][:2]
        evaluations = []
        for item, replacement, reason in options:
            attempt = {'source': item['source'], 'source_hash': item['version'],
                       'destination': replacement['source'], 'destination_hash': replacement['version'],
                       'reason': reason, 'status': 'checking'}
            report['merge_evaluations'].append(attempt)
            try:
                guard()
                workspace = Path(mkdtemp(prefix='plan-', dir=parent))
                evaluation = MergeEvaluation(config, db, item, replacement, workspace, guard, attempt)
            except _EVALUATION_ERRORS as error:
                _blocked(attempt, error)
                continue
            evaluations.append((item, replacement, reason, evaluation, attempt))
        if not evaluations:
            continue
        try:
            require_independent_plans([option[3] for option in evaluations])
        except _EVALUATION_ERRORS as error:
            for _, _, _, _, attempt in evaluations:
                _blocked(attempt, error)
            continue

        for item, replacement, reason, evaluation, attempt in evaluations:
            try:
                if not evaluation.evaluate('train'):
                    attempt['status'] = 'train_failed'
                    continue
                if not evaluation.evaluate('holdout'):
                    attempt['status'] = 'holdout_failed'
                    break
                entry = _commit(config, db, item, replacement, reason, evaluation, now, guard)
            except _EVALUATION_ERRORS as error:
                _blocked(attempt, error)
                break
            attempt.update(status='passed', archive_id=entry['archive_id'])
            retained.add(replacement['source'])
            retired.add(item['source'])
            if reason == 'covered_procedure':
                report['consolidations'].append({'source': item['source'], 'source_hash': item['version'],
                                                 'archive_id': entry['archive_id'], 'reason': reason,
                                                 'destination': replacement['source'],
                                                 'destination_hash': replacement['version']})
            report['automatic_archives'].append(entry)
            report['archives'].append(entry)
            break
        for _, _, _, _, attempt in evaluations:
            if attempt['status'] == 'checking':
                attempt['status'] = 'alternate_not_needed'
    return report


_EVALUATION_ERRORS = (OSError, KeyError, TypeError, ValueError, RuntimeError, sqlite3.Error,
                      subprocess.SubprocessError)


def _blocked(attempt, error):
    attempt.update(status='blocked', blocked_reason=sanitize(str(error))[:350])


def _retained_catalog(config, replacement, roles):
    """Verify the retained package in each approved catalog after the move."""
    from scripts.learning_batch import approved_catalog_probe
    from scripts.learning_candidates import verify_catalog

    path = config['root'] / replacement['source']
    checked = []
    for role in roles:
        options = role['options']
        if options in checked:
            continue
        probe = approved_catalog_probe(config, options, role['item']['name'])
        evidence = verify_catalog(path, harness=next(iter(options)), catalog_probe=probe)
        if not evidence['verified'] or evidence['target_hash'] != replacement['version']:
            raise ValueError('Retained catalog entry did not match the evaluated replacement')
        checked.append(options)
    return {'verified': True, 'target_hash': replacement['version'],
            'harnesses': sorted({name for options in checked for name in options})}


def _commit(config, db, item, replacement, reason, evaluation, now, guard):
    from scripts.learning_candidates import _candidate_lock

    root, state = config['root'], config['state']
    covered = reason == 'covered_procedure'

    def check_now(*, moved=None):
        # The original package is required for the evaluation input check.
        # Once moved, reload policy and recheck current evidence for both roles.
        if moved is None:
            evaluation.guard()
        else:
            guard()
            evaluation.verify_after_move()
        latest, passes = _inventory(config, db, now, moved=moved)
        selected = {i['source']: i for i in latest['inventory'] if i['selected_for_learning']}
        restored = {(e['source'], e['sha256']) for e in latest['archives'] if e.get('status') == 'restored'}
        policy = continuous_controls(config)
        if (not latest['policy']['automatic_archival']
                or (covered and not policy.get('merge_covered_skills'))
                or any(r['source'] not in selected for r in (item, replacement))
                or _archive_blockers(selected[item['source']], selected[replacement['source']],
                                     policy['archive_unused_after_days'], now, restored, db, passes, instruction)):
            raise ValueError('Curator outcome evidence changed during evaluation')

    def verify_after_move():
        proof = _retained_catalog(config, replacement, evaluation.roles)
        check_now(moved=item)
        return proof

    with curator._mutation_lock(root), _candidate_lock(state.absolute()):
        verification = evaluation.verify_current()
        left = curator._inside_no_links(root, Path(item['source']))
        expected = item['version'], item['modes']
        _, manifest = curator._manifest(root)
        if manifest['pins'].get(item['name']) == item['source']:
            raise ValueError('Curator source was pinned during evaluation')
        if any(record.get('status') in ('restored', 'archived', 'prepared') and record.get('source') == item['source']
               and record.get('sha256') == item['version'] for record in manifest['archives'].values()):
            raise ValueError('Curator source was restored during evaluation')
        if (curator._package_hash(left), tree_modes(left)) != expected:
            raise ValueError('Curator source changed during evaluation')
        instruction = _content(root, item)[2] if covered else None
        return curator.archive(root=root, skill=item['name'], source=item['source'], state_dir=state,
                               expected=expected, replacement=(replacement['source'], replacement['version']),
                               replacement_modes=replacement['modes'], verification=verification,
                               guard=check_now, verify_replacement=verify_after_move,
                               reason=('procedure_in_checked_broader_skill' if covered
                                       else 'unused_exact_duplicate_with_checked_replacement'))
