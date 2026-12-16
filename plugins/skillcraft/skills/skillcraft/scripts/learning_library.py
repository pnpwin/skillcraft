"""Periodic local library recommendations and opt-in redundant-package archival."""

from collections import Counter, defaultdict
import math
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import mkdtemp
import time

from scripts import learning_curator as curator
from scripts.learning import sanitize
from scripts.learning_merge_evaluation import MergeEvaluation, require_independent_plans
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


def _archive_blockers(item, replacement, days, now, restored):
    blockers = list(item['archive_blockers'])
    current = next((record for record in item['provenance']
                    if record['candidate_id'] in record['lineage_candidate_ids'][-1:]), {})
    created = next((record for record in item['provenance']
                    if record['candidate_id'] in record['lineage_candidate_ids'][:1]), {})
    version = item['version']
    if (created.get('publication_origin') in {None, 'manual'}
            or current.get('publication_origin') in {None, 'manual'}
            or not current.get('catalog_verified') or current.get('candidate_hash') != version
            or current.get('candidate_modes') != item.get('modes')):
        blockers.append('no_catalog_verified_automatic_lineage_for_current_version')
    stamp = current.get('published_at')
    if not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or stamp > now or now - stamp < days * 86400:
        blockers.append('current_version_has_not_completed_archive_observation_window')
    if item['loaded_turns_all_versions'] or item['usage'].get('evidence_count'):
        blockers.append('observed_skill_use')
    if not replacement['outcome'].get('independently_checked_first_pass'):
        blockers.append('replacement_has_no_independent_first_pass_result')
    if (item['source'], version) in restored:
        blockers.append('owner_restored_this_version')
    return blockers


def maintain(config, db, *, guard, now=None, directory=None):
    """Run one Curator pass under the caller's existing periodic worker lock."""
    root, state = config['root'], config['state']
    automation = config['automation']
    policy = continuous_controls(config)
    days = policy.get('archive_unused_after_days')
    allow_archive = (type(days) is int and days >= 1 and config.get('scope') == 'project'
                     and config.get('continuous_v1') and automation.get('improve') and automation.get('auto_apply')
                     and automation.get('ab_before_apply') is True
                     and automation['periodic_review']['mode'] == 'improve')
    report = curator.report(root=root, state_dir=state)
    stats = outcome_status(db, config)
    versions = {(item['name'], item['version']): item for item in stats.get('versions', [])}
    loads = Counter()
    for (name, _), row in versions.items():
        loads[name] += row['loaded_turns']
    recommendations, eligible = [], defaultdict(list)
    restored = {(entry['source'], entry['sha256']) for entry in report['archives']
                if entry.get('status') == 'restored'}
    report['automatic_archives'] = []
    report['merge_evaluations'] = []
    report['consolidations'] = []
    report['policy']['automatic_archival'] = allow_archive
    report['observed_turns'] = stats.get('observed_turns', 0)
    report['recommendations'] = recommendations
    for item in report['inventory']:
        settings = config.get('skills', {}).get(item['name'], {})
        item['selected_for_learning'] = (item['selected_for_learning']
                                         and settings.get('source') == item['source']
                                         and 'linked_target' not in settings
                                         and item['name'] not in config.get('excluded_skills', ()))
        try:
            live = curator._inside_no_links(root, Path(item['source']))
            item['version'] = curator._package_hash(live)
            item['modes'] = tree_modes(live)
        except (OSError, ValueError):
            item['archive_blockers'].append('package_identity_unavailable')
        outcome = versions.get((item['name'], item['version']), {})
        item.update(outcome=outcome, loaded_turns_all_versions=loads[item['name']])
        reasons = []
        if not item['selected_for_learning']:
            reasons.append('outside_learning_selection')
        elif not report['observed_turns']:
            reasons.append('no_completed_turn_coverage')
        elif not outcome.get('loaded_turns'):
            reasons.append('no_version_bound_loads_observed')
        elif not outcome.get('measured_tasks'):
            reasons.append('loaded_without_checked_or_reviewed_result')
        if outcome.get('failures') or outcome.get('corrections'):
            reasons.append('inspect_version_bound_failures_or_corrections')
            recommendations.append({'action': 'review_instructions', 'sources': [item['source']],
                                    'reason': reasons[-1]})
        if settings.get('protect_from_archive') is True and 'protected_from_archive' not in item['archive_blockers']:
            item['archive_eligible'] = False
            item['archive_blockers'].append('protected_from_archive')
        item['usage_reasons'] = reasons
    now = time.time() if now is None else now
    for left, right, reason, equivalent in _relationships(root, report['inventory'],
                                                          policy.get('semantic_grouping', True)):
        sources = [left['source'], right['source']]
        if reason == 'same_catalog_name':
            action = 'investigate_catalog_collision'
            for item in (left, right):
                item['usage_reasons'].append('competing_catalog_name')
        else:
            action = 'consider_reference' if reason == 'shared_instructions' else 'consider_merge'
        recommendations.append({'action': action, 'sources': sources, 'reason': reason})
        if reason == 'overlapping_procedures':
            recommendations.append({'action': 'consider_reference', 'sources': sources, 'reason': reason})
        if not (allow_archive and equivalent and report['observed_turns']):
            continue
        if reason == 'covered_procedure':
            if not policy.get('merge_covered_skills'):
                continue
            directions = [(left, right)]
        else:
            directions = [(left, right), (right, left)]
        for item, replacement in directions:
            blockers = _archive_blockers(item, replacement, days, now, restored)
            for role in (item, replacement):
                if config['skills'][role['name']].get('auto_apply') is False:
                    blockers.append('skill_automatic_changes_disabled')
            if reason == 'covered_procedure':
                instruction = _content(root, item)[2]
                if not checked_instruction(db, config, replacement['name'], replacement['version'], instruction):
                    blockers.append('no_checked_use_of_the_covered_procedure')
            if blockers:
                item.setdefault('automatic_archive_blockers', {})[replacement['source']] = blockers
            else:
                eligible[item['source']].append((item, replacement, reason))

    if not eligible:
        return report
    parent = (directory or state / 'periodic-reviews') / 'curator'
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
                entry = _commit(config, db, item, replacement, reason, evaluation)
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


def _commit(config, db, item, replacement, reason, evaluation):
    from scripts.learning_candidates import _candidate_lock

    root, state = config['root'], config['state']
    with curator._mutation_lock(root), _candidate_lock(state.absolute()):
        verification = evaluation.verify_current()
        left = curator._inside_no_links(root, Path(item['source']))
        expected = item['version'], item['modes']
        latest_versions = outcome_status(db, config).get('versions', [])
        if (any(row['name'] == item['name'] and row['loaded_turns'] for row in latest_versions)
                or not any(row['name'] == replacement['name'] and row['version'] == replacement['version']
                           and row['independently_checked_first_pass'] for row in latest_versions)):
            raise ValueError('Curator outcome evidence changed during evaluation')
        covered = reason == 'covered_procedure'
        if covered and not checked_instruction(db, config, replacement['name'], replacement['version'],
                                               _content(root, item)[2]):
            raise ValueError('Curator checked use of the covered procedure changed during evaluation')
        _, manifest = curator._manifest(root)
        if manifest['pins'].get(item['name']) == item['source']:
            raise ValueError('Curator source was pinned during evaluation')
        if any(record.get('status') == 'restored' and record.get('source') == item['source']
               and record.get('sha256') == item['version'] for record in manifest['archives'].values()):
            raise ValueError('Curator source was restored during evaluation')
        if (curator._package_hash(left), tree_modes(left)) != expected:
            raise ValueError('Curator source changed during evaluation')
        return curator.archive(root=root, skill=item['name'], source=item['source'], state_dir=state,
                               expected=expected, replacement=(replacement['source'], replacement['version']),
                               replacement_modes=replacement['modes'], verification=verification,
                               guard=evaluation.guard,
                               reason=('procedure_in_checked_broader_skill' if covered
                                       else 'unused_exact_duplicate_with_checked_replacement'))
