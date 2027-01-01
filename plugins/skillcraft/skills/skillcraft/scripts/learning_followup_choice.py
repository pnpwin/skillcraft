"""Report-only selection on prospective forced-use trials. Never authorizes a change."""
from collections import defaultdict
import re
import sqlite3

from scripts.learning_followup_samples import independent_requests
from scripts.learning_followup_scoring import HERMES_PROTOCOL
from scripts.learning_journal import _digest
from scripts.learning_scheduler_registry import EnrollmentUnavailable, InspectionStopped


def _series(key, rows, arms, *, independent=True):
    """Check all competitors on the same tasks, including control vs control."""
    complete = [r['grades'] for r in rows if r['state'] == 'matched' and r['status'] == 'consumed'
                and set(r['grades']) == set(arms) and all(v in ('pass', 'fail') for v in r['grades'].values())]
    stats = dict(zip(('client', 'profile_id', 'protocol'), key))
    stats.update(complete_tasks=len(complete), attempts=len(rows))
    if not independent:
        return stats, None, 'dependent_inputs'
    if len(complete) != len(rows):
        return stats, None, 'incomplete_comparison'
    # Historical pairs and charges remain visible. Their old digest
    # cannot distinguish a stable respondent from a model switch.
    if stats['client'] == 'hermes' and not re.fullmatch(HERMES_PROTOCOL + r'[0-9a-f]{64}', str(stats['protocol'])):
        return stats, None, 'unconfirmed_response_models'
    successes = {arm: {i for i, g in enumerate(complete) if g[arm] == 'pass'} for arm in arms}
    any_pass = set().union(*successes.values())
    if not any_pass:
        return stats, None, 'no_success'
    unbeaten = [arm for arm in arms if successes[arm] == any_pass]
    if not unbeaten:
        return stats, None, 'conflicting_results'
    if len(unbeaten) > 1:
        return stats, None, 'quality_parity_unproven'
    best, = unbeaten
    wins = min(len(any_pass - successes[b]) for b in arms if b != best)
    # Under conditionally fair discordant signs, the chance of w wins
    # before the first loss is at most 2^-w even with repeated looks.
    # Cover every ordered pair, including selection of the leader.
    bound = min(1.0, len(arms) * (len(arms) - 1) * 2.0 ** -wins)
    stats.update(weakest_wins=wins, error_bound=bound)
    if bound > .05:
        return stats, None, 'insufficient_evidence'
    return stats, best, 'consistent_wins'


def _independent(db, config, rows):
    if any(not r['first_attempt'] or not r['prompt_key'] or not r['session_id']
           or not r['protocol'] or not r['client'] or r['profile_id'] is None for r in rows):
        return False
    if (len({r['prompt_key'] for r in rows}) != len(rows)
            or len({r['task'] for r in rows}) != len(rows)
            or len({(r['harness'], r['profile_id'], r['session_id']) for r in rows}) != len(rows)):
        return False
    try:
        return independent_requests(db, config, [r['attempt'] for r in rows])
    except (InspectionStopped, EnrollmentUnavailable, OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return False


def _choose(db, config, series, event, erased, regression):
    rows = [r for _, group in series for r in group]
    first = rows[0]
    arms = ('published', 'without_skill') + (('previous_skill',) if first['previous_version'] else ())
    independent = _independent(db, config, rows)
    scores = [_series(key, group, arms, independent=independent) for key, group in series]
    report = {k: first[k] for k in ('source_id', 'publication_id', 'version', 'previous_version')}
    report.update(choice='abstain', action='none', discovery='not_measured', net_savings=None,
                  complete_tasks=sum(s['complete_tasks'] for s, _, _ in scores),
                  groups=[dict(s, leader=leader, reason=reason) for s, leader, reason in scores])
    if (not event or _digest(event['event_id']) != first['publication_id']
            or (event['after_hash'], event['before_hash']) != (first['version'], first['previous_version'])
            or not all(r['in_window'] for r in rows)):
        return dict(report, reason='stale_publication')
    if erased is not None and erased * 1000 >= first['opened_ms']:
        return dict(report, reason='incomplete_history')
    if not independent:
        return dict(report, reason='dependent_inputs')
    reasons = {reason for _, choice, reason in scores if not choice}
    for reason in ('incomplete_comparison', 'unconfirmed_response_models', 'conflicting_results', 'no_success',
                   'quality_parity_unproven', 'insufficient_evidence'):
        if reason in reasons:
            return dict(report, reason=reason)
    choices = {choice for _, choice, _ in scores}
    if len(choices) != 1:
        return dict(report, reason='conflicting_groups')
    winner, = choices
    if winner == 'published' and regression:
        return dict(report, reason='observed_regression')
    return dict(report, choice=winner, reason='consistent_wins')


def decisions(db, identity, groups, active, config):
    if not groups:
        return []
    by_publication = defaultdict(list)
    for key, rows in groups.items():
        by_publication[key[:2]].append((key[4:], rows))
    # Erasure deliberately removes every publication link. No surviving
    # series in the same journal can prove it did not lose that result.
    erased = db.execute("SELECT max(updated) FROM followup_runs WHERE attempt IS NULL").fetchone()[0]
    # A late mirror gets a new journal sequence even for an old task.
    # Prefer the original attempt start. A fresh session can also prove
    # a lower bound. Only live local capture can rely on sequence alone.
    regressions = {r[0] for r in db.execute("""
        SELECT DISTINCT p.source_id FROM followup_publications p
        JOIN outcome_reads r USING(source_id,version)
        JOIN outcome_attempts a ON a.id=r.attempt JOIN outcome_events e ON e.attempt=a.id
        LEFT JOIN followup_samples s ON s.attempt=a.id AND s.source_id=p.source_id
          AND s.publication_id=p.publication_id AND s.grant_id=p.grant_id
        WHERE p.grant_id=? AND a.user_seq>p.after_seq AND e.kind='verdict'
          AND (a.finished_at_ms IS NULL OR a.finished_at_ms>p.opened_ms)
          AND (a.started_at_ms>p.opened_ms OR (a.started_at_ms IS NULL AND
               (s.started_ms>p.opened_ms OR (s.started_ms IS NULL AND a.origin='live'))))
          AND e.origin IN ('feedback','task_check','artifact') AND e.status IN ('failure','correction')
        """, (identity,))}
    current = active()
    return [_choose(db, config, series, current.get(source), erased, source in regressions)
            for (source, _), series in sorted(by_publication.items())]
