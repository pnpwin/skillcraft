"""One bounded, consent-checked procedure comparison per ordinary Reflect batch."""
from itertools import combinations
import json

from scripts.learning_automation import options
from scripts.runtime import ModelLaunchDenied, model_consent


class _ProjectDenied(ModelLaunchDenied):
    """Losing the project stops planning, including local fallback."""


def _records(config, reader, selected):
    from scripts.learning_history import _excerpt
    from scripts.learning_tasks import _turn_key
    from scripts.learning_turn_facts import turn_facts

    records = []
    for index, row in enumerate(selected, 1):
        values = json.loads(row['details'])
        request, answer = (_excerpt(values[key], limit=None) for key in ('prompt', 'answer'))
        actions = turn_facts(reader, *_turn_key(row), config=config).get('actions', [])
        sequence = ['/'.join(str(a.get(k, '')) for k in ('area', 'operation', 'status')) for a in actions]
        outcome = {'answer': answer[:500], 'actions': sequence[-12:]}
        if previous := values.get('previous_dialogue'):
            outcome['prior_result'] = _excerpt(previous['answer'], limit=None)[:180]
        records.append({'id': index, 'session': str((row['harness'], row['session'])), 'turn': str(index),
                        'request': request[:500], 'outcome': json.dumps(outcome, ensure_ascii=False)})
    return records


def comparisons(config, db, reload_config, scope_hash, *, focus=None, early_witness=None, reader=None):
    from scripts import learning_dispatch
    from scripts.learning_batch import _scope_hash, _table_exists
    from scripts.learning_history_repeated import MAX_OBSERVATIONS, review_repeated
    from scripts.learning_profile import reflection_harnesses, reflection_optimizer
    from scripts.learning_retries import retry_policy
    from scripts.learning_scheduler_registry import EnrollmentUnavailable, InspectionStopped
    from scripts.learning_task_target import prepared_inputs
    from scripts.learning_tasks import current_candidates, _turn_key

    if (not reload_config or not config.get('activity_v1') or not config.get('continuous_v1')
            or not options(config['automation'], 'continuous_learning')['semantic_grouping']):
        return None
    if reader is None:
        reader = db
    claim_reader = reader if reader is not db else None

    def current():
        try:
            policy = reload_config()
            if (not policy or not policy.get('continuous_v1') or policy['root'] != config['root']
                    or policy['state'] != config['state'] or _scope_hash(policy) != scope_hash
                    or policy.get('automation_needs_approval')):
                raise PermissionError('Learning approval changed before comparison')
        except (OSError, ValueError, EnrollmentUnavailable) as error:
            # A denied automatic claim must not become an ordinary failed
            # comparison, even if the same policy is immediately restored.
            raise _ProjectDenied('Learning approval changed before comparison') from error

    def group(available, reviewed):
        pool = []
        for entry in available:
            detail = json.loads(entry['details'])
            if entry.get('multiple') or detail.get('native_result') or detail.get('test_diagnostic'):
                continue
            pool.append(entry)
        # Compare new examples with earlier unused evidence even after a skip.
        fresh = [row for row in pool if row['id'] not in reviewed]
        if focus is not None:
            fresh = [row for row in fresh if _turn_key(row) == focus]
        if not fresh:
            return set()
        prior = [row for row in pool if row['id'] in reviewed]
        if focus is not None:
            prior += [row for row in pool if row['id'] not in reviewed and _turn_key(row) != focus]
        selected = fresh[:MAX_OBSERVATIONS // 2] + prior[-MAX_OBSERVATIONS // 2:]
        remaining = MAX_OBSERVATIONS - len(selected)
        selected.extend(fresh[MAX_OBSERVATIONS // 2:][:remaining])
        def compatible(a, b):
            return ((a['skill'], a['version']) == (b['skill'], b['version'])
                    and (a['harness'], a['session']) != (b['harness'], b['session'])
                    and a['independent'] != b['independent']
                    and (a['id'] not in reviewed or b['id'] not in reviewed))
        # Bound the comparison to a single routing decision. Never include a
        # bystander from a different skill, version or unpaired session.
        cohort = [row for row in selected if any(
            row is not other and compatible(row, other) and row['topic'] != other['topic'] for other in selected)]
        if not cohort:
            return set()
        name, version = cohort[0]['skill'], cohort[0]['version']
        selected = [row for row in cohort if (row['skill'], row['version']) == (name, version)]
        settings = config.get('skills', {}).get(name, {})
        records = _records(config, reader, selected)

        def reselect():
            # Planning precedes materialization. Several turns can still have
            # no observation ID. Match their witnesses in the original order.
            live = current_candidates(reader, config, selected)
            if len(live) != len(selected) or _records(config, reader, live) != records:
                raise ValueError('Procedure comparison sources changed')
            return live

        harnesses = reflection_harnesses(config, settings, skill_name=name)
        override = reflection_optimizer(config, settings, skill_name=name)
        if not harnesses:
            return set()
        approved = {**config, 'automation': {**config['automation'], 'harnesses': harnesses, 'optimizer': override}}
        # The batch lock serializes creation. Release the SQLite writer before inference.
        reader.commit()
        batch_id = reader.execute("SELECT COALESCE((SELECT seq FROM sqlite_sequence "
                                  "WHERE name='learning_batches'),0)+1").fetchone()[0]
        witness = early_witness + ':procedure-comparison' if early_witness else None
        if witness and learning_dispatch.current() and _table_exists(reader, 'after_turn_attempts'):
            # Planning precedes the batch insert. Another batch may have taken
            # the next ID while this exact turn was waiting for retry budget.
            previous = reader.execute('SELECT batch_id FROM after_turn_attempts WHERE witness=?', (witness,)).fetchone()
            if previous:
                batch_id = previous[0]
        attempt = config['state'] / 'batches' / str(batch_id) / 'procedure-comparison'

        reserved = False
        refunds = []
        explicit = learning_dispatch.current() is None

        def reserve_initial():
            nonlocal reserved
            if not witness:
                return
            from scripts.learning_after_turn import reserve_attempt

            if reserve_attempt(db, witness, batch_id, claim_reader=claim_reader) != 'reserved':
                raise ValueError('The procedure comparison has no available initial attempt')
            reserved = True

        try:
            from scripts.learning_timing_background import job as timing_job, timing_policy
            if claim_reader is not None:
                claim_reader.check()
            # Check values, without treating JSON keys as example text.
            material = [(row['request'], json.loads(row['outcome'])) for row in records]
            with (model_consent(current, after_inputs=current), prepared_inputs(config, reader, material, reselect),
                  retry_policy(config, db, batch_id, witness, on_declined_retry=refunds.append if explicit else None),
                  timing_job(db, config, 'comparison', 'observation', selected[0]['id'],
                             early_witness=early_witness, rows=selected, origin='observations', reader=reader,
                             reload_config=lambda: timing_policy(config))):
                lessons = review_repeated(approved, records, attempt, skill_name=name,
                                          reserve_initial=reserve_initial)
        except ModelLaunchDenied as error:
            # Settle explicit prepayments outside the model error handler.
            # A busy journal must never turn a denial into ordinary grouping.
            if explicit and reserved and not error.previous_attempts:
                refunds.append(witness)
            if refunds:
                from scripts.learning_after_turn import release_attempt

                for key in refunds:
                    release_attempt(db, key, batch_id)
                db.commit()
            if isinstance(error, _ProjectDenied):
                raise InspectionStopped from error
            # A rejected input can end the check before its final policy read.
            try:
                current()
            except _ProjectDenied as stopped:
                raise InspectionStopped from stopped
            return None  # The planner must refresh the local fallback as well.
        except (ValueError, OSError):
            # A failed comparison has no authority over the ordinary planner.
            return set()
        pairs = set()
        for lesson in lessons:
            evidence = [selected[cite['source_id'] - 1] for cite in lesson['evidence']]
            for left, right in combinations(evidence, 2):
                if compatible(left, right):
                    pairs.add(frozenset((left['witness'], right['witness'])))
        return pairs
    return group
