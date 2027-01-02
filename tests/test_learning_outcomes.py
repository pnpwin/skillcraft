"""Synthetic journal and package fixtures for continuous outcomes."""

from contextlib import closing, nullcontext
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_curator, learning_library, learning_periodic
from scripts import learning_journal, learning_journal_schema
from scripts import learning_merge_evaluation, learning_script_ab, learning_worker, run_eval
from scripts.learning_automation import automation_approval
from scripts.learning_observations import SCHEMA, write_observation
from scripts.learning_outcomes import continuous_controls, publication_outcomes, status
from scripts.learning_promotion import directory_identity, tree_modes
from scripts.utils import digest, tree_hash, write_json
from tests import isolated_home


OLD = 'a' * 64
NEW = 'b' * 64


class JournalFixture(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_home())
        self.db = self.enterContext(closing(sqlite3.connect(':memory:')))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(learning.SCHEMA + SCHEMA)
        self.policy = {'track_reuse_after_patch': True, 'detect_regressions': True}
        self.config = {'automation': {'continuous_learning': self.policy}}

    def turn(self, session, version, name='fixture', *, bindings=None, key='same-prompt', turn='first'):
        pair = ('codex', session, turn)
        self.db.executemany(
            'INSERT INTO messages(harness,session,turn,role,bindings,case_key) VALUES (?,?,?,?,?,?)',
            [(*pair, 'user', '{}', key),
             (*pair, 'assistant', json.dumps({name: version} if bindings is None else bindings), None)],
        )
        return pair

    def feedback(self, pair, version, kind, event='followup'):
        write_observation(self.db, *pair, event, kind, 'fixture', 'group',
                          bindings={'fixture': version}, excerpt='Explicit feedback about the first result.',
                          details={'review_turn': event})

    def checked(self, pair, version, name='fixture', *, value='one', corrected=False):
        receipt = {'bindings': {name: version}, 'tools': 'proof', 'writer': 'write-event',
                   'events': ['write-event'], 'corrected': corrected,
                   'result': {'family': 'file-output', 'input': value, 'checks': ['verified']}}
        self.db.execute('INSERT INTO task_checks VALUES (?,?,?,?,?,?,?)',
                        (*pair, 'policy', '{}', 'verified', json.dumps(receipt)))

class OutcomesTests(JournalFixture):
    def setUp(self):
        super().setUp()
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = root / 'fixture'
        self.source.mkdir()
        (self.source / 'SKILL.md').write_text('Synthetic skill')
        self.config.update(root=root, scope='project', skills={'fixture': {'source': 'fixture'}},
                           sources=['sessions'])
        learning_journal_schema.ensure(self.db, self.config)

    def turn(self, session, version, name='fixture', *, bindings=None, key='same-prompt',
             client='codex_cli', turn='first', task=None):
        pair = super().turn(session, version, name, bindings=bindings, key=key, turn=turn)
        if client == 'opencode':
            self.db.execute("UPDATE messages SET harness='opencode' WHERE session=?", (session,))
            pair = ('opencode', *pair[1:])
        learning_journal.record(self.db, self.config, pair,
                                loaded=[{'path': str(self.source / 'SKILL.md'), 'snapshot_hash': version,
                                         'hash': 'c' * 64}], bindings=bindings or {name: version},
                                facts={'journal': {'client': client, 'task_id': task}})
        return pair

    def revisited(self, *, first_only=False):
        state = self.source.parent / 'state'
        self.config['state'] = state
        target = str(self.source)
        revisions = [('one', OLD, NEW, 10), ('two', NEW, OLD, 20), ('three', OLD, NEW, 30)]
        for key, before, after, stamp in (revisions[:1] if first_only else revisions):
            write_json(state / 'candidates' / key / 'candidate.json', {
                'id': key, 'name': 'fixture', 'kind': 'revision', 'status': 'applied_manual',
                'candidate_hash': after, 'source_hash': before, 'source_path': target, 'target_path': target,
                'catalog': {'verified': True, 'target_hash': after},
                'publication': {'active': True, 'event_id': f'{key}:{after}', 'name': 'fixture',
                                'before_hash': before, 'after_hash': after, 'created_at': stamp,
                                'confirmed_at': stamp + 1},
                'promotion': {'timestamp': stamp, 'source': target, 'before_hash': before, 'after_hash': after},
            })

    def dated(self, session, version, start, end=None, **options):
        pair = self.turn(session, version, **options)
        self.db.execute("""UPDATE outcome_attempts SET started_at_ms=?,finished_at_ms=? WHERE answer_seq=(
            SELECT seq FROM messages WHERE harness=? AND session=? AND turn=? AND role='assistant')""",
                        (start, start if end is None else end, *pair))
        return pair

    def test_first_publication_excludes_exchange_but_keeps_adjacent_tasks(self):
        self.revisited(first_only=True)
        self.feedback(self.dated('earlier', OLD, 9000, 10000), OLD, 'success')
        self.feedback(self.dated('prior', OLD, 9000, 9999), OLD, 'success')
        self.feedback(self.dated('at-confirmation', NEW, 11000, 11500), NEW, 'failure')
        self.feedback(self.dated('across', NEW, 9999, 11001), NEW, 'correction')
        self.feedback(self.dated('after', NEW, 11001), NEW, 'failure')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['matched_measured_tasks'], {'previous': 1, 'active': 1})
        self.assertEqual(result['active']['failures'], 1)
        self.assertFalse(result['risk'])
        self.assertEqual(sum(v['loaded_turns'] for v in status(self.db, self.config)['versions']), 5)
        self.feedback(self.dated('another', NEW, 12000), NEW, 'failure')
        self.assertTrue(publication_outcomes(self.db, self.config)('fixture', NEW, OLD)['risk'])

    def test_first_publication_keeps_unknown_times_and_checks_available_ones(self):
        self.revisited(first_only=True)
        self.feedback(self.dated('prior', OLD, None), OLD, 'success')
        self.feedback(self.dated('inside', NEW, None, 11000), NEW, 'failure')
        self.feedback(self.dated('later', NEW, None, 11001), NEW, 'failure')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['matched_measured_tasks'], {'previous': 1, 'active': 1})
        self.assertFalse(result['risk'])

    def test_first_publication_without_confirmation_keeps_legacy_evidence(self):
        self.revisited(first_only=True)
        path = self.config['state'] / 'candidates' / 'one' / 'candidate.json'
        record = json.loads(path.read_text())
        del record['publication']['confirmed_at']
        write_json(path, record)
        self.feedback(self.dated('prior', OLD, 9000), OLD, 'success')
        self.feedback(self.dated('later', NEW, 12000), NEW, 'failure')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['matched_measured_tasks'], {'previous': 1, 'active': 1})

    def test_first_publication_keeps_standalone_evidence_but_not_overlapping_sessions(self):
        from scripts.learning_outcomes import publication_turns

        self.revisited(first_only=True)
        crossed = self.dated('cross', NEW, 9900, 11500)
        for origin, pair in [('ab', ('codex', 'independent', 'case')),
                             ('session', ('codex', 'legacy', 'example')), ('session', crossed)]:
            learning.record(self.db, pair[1], 'fixture', NEW, origin, *pair, pair[1], pair[1],
                            'failure', 'Comparison found a missing row.', True)
        turns = publication_turns(self.db, self.config)
        evidence = learning_periodic._evidence(self.db, self.config, 'fixture', NEW,
                                               active_review=True, turns=turns.get(('fixture', NEW)))
        self.assertCountEqual([row['case_id'] for row in evidence], ['independent', 'legacy'])

    def test_returning_version_separates_both_periods_before_counting(self):
        self.revisited()
        for session, version, at, kind in [
                ('prior-b', NEW, 12000, 'failure'), ('prior-b2', NEW, 15000, 'failure'),
                ('prior-a', OLD, 9000, 'failure'), ('current-a', OLD, 22000, 'success')]:
            self.feedback(self.dated(session, version, at), version, kind)
        with patch.object(learning, '_published_comparison', side_effect=AssertionError('status only')):
            before = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual((before['active']['loaded_turns'], before['previous']['loaded_turns']), (0, 1))
        self.assertFalse(before['risk'])
        self.feedback(self.dated('current-b', NEW, 32000), NEW, 'success')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['matched_measured_tasks'], {'active': 1, 'previous': 1})
        self.assertEqual(result['observed_trend'], 'same_observed_first_pass')
        self.assertEqual(sum(v['loaded_turns'] for v in status(self.db, self.config)['versions']), 5)

    def test_earlier_copy_cannot_invalidate_checked_success(self):
        self.revisited()
        first = self.dated('early', NEW, 14000)
        self.checked(first, NEW, corrected=True)
        self.checked(self.dated('baseline', OLD, 23000), OLD)
        self.checked(self.dated('latest', NEW, 33000), NEW)
        self.feedback(first, NEW, 'correction')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['matched_first_pass_rate'], {'active': 1, 'previous': 1})
        self.assertFalse(result['signals'])

    def test_exchange_times_unknown_and_overlap_do_not_assign_failures(self):
        self.revisited()
        self.feedback(self.dated('a', OLD, 22000), OLD, 'success')
        for index, (start, end) in enumerate([(None, None), (30000, 30000), (31000, 32000), (29000, 34000)]):
            self.feedback(self.dated(f'cross-{index}', NEW, start, end), NEW, 'failure')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['active']['loaded_turns'], 0)
        self.assertFalse(result['risk'])

    def test_new_independent_failures_still_raise_a_risk_after_return(self):
        self.revisited()
        self.feedback(self.dated('good', OLD, 25000), OLD, 'success')
        for source in ('task1', 'task2'):
            self.feedback(self.dated(source, NEW, 35000), NEW, 'correction')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertTrue(result['risk'])
        self.assertEqual(result['matched_measured_tasks'], {'active': 2, 'previous': 1})

    def test_conflicting_confirmation_is_not_an_undated_legacy_publication(self):
        self.revisited()
        path = self.config['state'] / 'candidates' / 'two' / 'candidate.json'
        record = json.loads(path.read_text())
        record['publication']['confirmed_at'] = 35
        write_json(path, record)
        self.feedback(self.dated('good', OLD, 25000), OLD, 'success')
        for source in ('task1', 'task2'):
            self.feedback(self.dated(source, NEW, 37000), NEW, 'failure')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['matched_families'], 0)
        self.assertFalse(result['risk'])

    def test_planner_does_not_send_old_evidence_when_the_same_hash_returns(self):
        self.revisited()
        self.config.update(fingerprint='policy')
        self.config['automation'].update(improve=True, ab_before_apply=False)
        policy = {'mode': 'improve', 'include_existing': True, 'max_skills_per_batch': 1}
        learning_periodic._ensure_review_state(self.db)
        active = {'fixture': (str(self.source), NEW)}
        with patch.object(learning_periodic, '_active_sources', return_value=active):
            for session, start in [('old', 14000), ('new', 34000)]:
                pair = self.dated(session, NEW, start)
                self.feedback(pair, NEW, 'correction')
                self.db.execute("""UPDATE observations SET details=?,case_id='example' WHERE session=?""",
                                (json.dumps({'prompt': 'Build a numeric table.', 'answer': 'Table',
                                             'review_turn': 'feedback'}), session))
                learning.record(self.db, session, 'fixture', NEW, 'session', *pair, session, 'example',
                                'correction', 'Verified correction for this table.', True)
                planned, = learning_periodic._plans(self.config, self.db, policy)
                ids = {row['id'] for row in planned['evidence']}
                self.assertEqual(ids, set() if session == 'old' else {'observation:2', 'evidence:2'})
        for table in ('observations', 'evidence'):
            self.assertEqual(self.db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 2)

    def test_retry_spanning_publications_cannot_supply_a_new_first_pass(self):
        self.revisited()
        self.checked(self.dated('a', OLD, 22000), OLD)
        self.dated('same', NEW, 15000, task='revisited-task')
        self.checked(self.dated('same', NEW, 35000, turn='retry', task='revisited-task'), NEW)
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['active']['measured_tasks'], 0)
        self.assertFalse(result['signals'])

    def test_exact_failure_in_latest_period_survives_a_retry_from_an_older_period(self):
        self.revisited()
        self.dated('earlier', OLD, 22000)
        self.direct_failure('latest')
        self.db.execute("""UPDATE outcome_attempts SET ordinal=2,started_at_ms=32000,finished_at_ms=33000,
                        task=(SELECT task FROM outcome_attempts JOIN messages ON seq=answer_seq WHERE session='earlier')
                        WHERE answer_seq=(SELECT seq FROM messages WHERE session='latest' AND role='assistant')""")
        outcome = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(outcome['signals'], ['independently_checked_failure'])
        self.assertTrue(outcome['risk'])
        self.assertEqual(outcome['matched_families'], 0)

    def test_followup_without_a_read_preserves_the_original_period(self):
        self.revisited()
        self.feedback(self.dated('previous', OLD, 22000), OLD, 'success')
        self.feedback(self.dated('current', NEW, 33000), NEW, 'success')
        followup = super().turn('previous', OLD, bindings={}, turn='followup')
        user = self.db.execute("""SELECT seq FROM messages WHERE harness=? AND session=? AND turn=?
                                AND role='user'""", followup).fetchone()[0]
        learning_journal.pending_link(self.db, self.config, followup, user, 'first', 'correction')
        learning_journal.record(self.db, self.config, followup, facts={'journal': {
            'client': 'codex_cli', 'started_at_ms': 34000, 'finished_at_ms': 34100}})
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['previous']['corrections'], 1)
        self.assertEqual(result['matched_first_pass_rate'], {'active': 1, 'previous': 0})

    def test_existing_reflect_policy_gets_observation_defaults_without_mutation_permissions(self):
        config = {'automation': {'reflect': True}}
        actual = continuous_controls(config)
        self.assertTrue(actual['track_reuse_after_patch'])
        self.assertTrue(actual['detect_regressions'])
        self.assertTrue(actual['curator'])
        self.assertIsNone(actual['archive_unused_after_days'])
        self.assertFalse(actual['rollback_on_regression'])
        self.assertNotIn('continuous_learning', config['automation'])

    def test_exact_loads_measurement_and_later_user_correction(self):
        self.feedback(self.turn('previous-pass', OLD), OLD, 'success')
        bad = self.turn('active-late-correction', NEW)
        self.feedback(bad, NEW, 'success')
        self.feedback(bad, NEW, 'correction', 'later-comment')
        self.feedback(self.turn('active-pass', NEW), NEW, 'success')
        self.turn('active-no-verdict', NEW)
        self.turn('ambiguous', NEW, bindings={'fixture': NEW, 'other': OLD})
        report = status(self.db, self.config)
        versions = {(row['name'], row['version']): row for row in report['versions']}
        sample = versions['fixture', NEW]
        self.assertEqual((sample['loaded_turns'], sample['unmeasured_loads']), (4, 2))
        self.assertEqual((sample['repeated_first_pass'], sample['repeated_tasks']), (1, 2))
        self.assertEqual(sample['repeated_first_pass_rate'], .5)
        compared = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(compared['observed_trend'], 'lower_observed_first_pass')
        self.assertEqual(compared['signals'], ['correction_or_failure_in_previously_passing_family'])
        self.assertFalse(compared['risk'])

    def test_checked_retries_are_deduplicated_and_prior_attempt_is_not_first_pass(self):
        self.checked(self.turn('checked-1', NEW), NEW, value='input-a')
        self.checked(self.turn('checked-replay', NEW), NEW, value='input-a')
        self.checked(self.turn('checked-corrected', NEW), NEW, value='input-b', corrected=True)
        version, = status(self.db, self.config)['versions']
        self.assertEqual((version['loaded_turns'], version['measured_tasks']), (3, 2))
        self.assertEqual((version['repeated_first_pass'], version['repeated_tasks']), (1, 2))
        self.assertEqual(version['independently_checked_first_pass'], 1)
        self.policy['track_reuse_after_patch'] = False
        self.assertEqual(status(self.db, self.config), {'status': 'disabled'})

    def corrected_retry(self, session, value, *, key='same-prompt', client='codex_cli'):
        self.feedback(self.turn(session, NEW, task='linked', client=client, key=key), NEW, 'correction')
        retry = self.turn(session, NEW, turn='retry', task='linked', client=client)
        if value:
            self.checked(retry, NEW, value=value)
        return retry

    def test_late_verified_retry_deduplicates_a_correction_without_losing_attempts(self):
        self.feedback(self.turn('prior', OLD), OLD, 'success')
        self.corrected_retry('one', 'same')
        retry = self.corrected_retry('two', None)
        before = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertTrue(before['risk'])
        self.checked(retry, NEW, value='same')
        result = publication_outcomes(self.db, self.config, include_evidence=True)('fixture', NEW, OLD)
        self.assertFalse(result['risk'])
        self.assertEqual(result['matched_measured_tasks'], {'previous': 1, 'active': 1})
        active = result['active']
        self.assertEqual((active['loaded_turns'], active['measured_tasks'], active['corrections']), (4, 1, 1))
        self.assertEqual((active['first_pass'], active['independently_checked_first_pass']), (0, 0))
        facts = [row for row in result['evidence'] if row['role'] == 'current']
        self.assertEqual(len({f['unit_id'] for f in facts}), 1)
        self.assertEqual(len({f['attempt_id'] for f in facts}), 4)
        self.assertEqual(sum(f['task_check'] for f in facts), 2)

    def test_retry_identity_uses_the_checked_input_and_its_client(self):
        self.feedback(self.turn('prior', OLD), OLD, 'success')
        self.corrected_retry('one', 'pear')
        self.corrected_retry('two', 'pear', key='different-prompt')
        self.corrected_retry('desktop', 'pear', client='codex_desktop')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['active']['measured_tasks'], 2)
        self.assertFalse(result['risk'])

    def test_distinct_verified_retries_keep_a_repeated_problem(self):
        self.feedback(self.turn('prior', OLD), OLD, 'success')
        self.corrected_retry('one', 'pear')
        self.corrected_retry('two', 'plum')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['active']['corrections'], 2)
        self.assertTrue(result['risk'])

    def test_replay_cannot_erase_the_original_correction_family(self):
        self.feedback(self.turn('prior', OLD), OLD, 'success')
        for replay_first in (True, False):
            for kind in ('direct', 'retry', 'corrected'):
                with self.subTest(replay_first=replay_first, kind=kind):
                    self.check_family_replay(replay_first, kind)

    def check_family_replay(self, replay_first, kind):
        self.db.execute('SAVEPOINT delivery')
        if not replay_first:
            self.corrected_retry('one', 'pear')
        replay = self.turn('pass', NEW, key='other', task='copy')
        if kind == 'corrected':
            self.feedback(replay, NEW, 'correction')
        if kind != 'direct':
            replay = self.turn('pass', NEW, turn='retry', task='copy')
        self.checked(replay, NEW, value='pear')
        if replay_first:
            self.corrected_retry('one', 'pear')
        self.corrected_retry('two', 'plum')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.db.execute('ROLLBACK TO delivery')
        self.db.execute('RELEASE delivery')
        self.assertEqual(result['active']['measured_tasks'], 2)
        self.assertEqual(result['matched_measured_tasks']['active'], 2)
        self.assertTrue(result['risk'])

    def test_client_switch_or_missing_client_cannot_reopen_for_regression(self):
        for previous, current in [('codex_cli', 'codex_desktop'), ('codex_cli', 'opencode'),
                                  ('codex', 'codex'), ('codex', 'codex_cli')]:
            with self.subTest(previous=previous, current=current):
                self.db.execute('SAVEPOINT example')
                self.feedback(self.turn('old', OLD, client=previous), OLD, 'success')
                self.feedback(self.turn('bad1', NEW, client=current), NEW, 'failure')
                self.feedback(self.turn('bad2', NEW, client=current), NEW, 'correction')
                result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
                self.db.execute('ROLLBACK TO example')
                self.db.execute('RELEASE example')
                self.assertEqual(result['matched_families'], 0)
                self.assertEqual(result['observed_trend'], 'insufficient_evidence')
                self.assertFalse(result['signals'])
                self.assertFalse(result['risk'])

    def test_legacy_turns_without_read_receipts_do_not_supply_a_client(self):
        for uid, version in (('old', OLD), ('bad1', NEW), ('bad2', NEW)):
            self.feedback(super().turn(uid, version), version, 'success' if version == OLD else 'failure')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['matched_families'], 0)
        self.assertFalse(result['risk'])
        self.assertEqual(sum(r['measured_tasks'] for r in status(self.db, self.config)['versions']), 3)

    def test_two_partial_signals_from_different_clients_or_families_do_not_add_up(self):
        for i, (client, family) in enumerate([('codex_cli', 'one'), ('codex_desktop', 'one'),
                                              ('codex_cli', 'two')]):
            self.feedback(self.turn(f'good-{i}', OLD, client=client, key=family), OLD, 'success')
            self.feedback(self.turn(f'bad-{i}', NEW, client=client, key=family), NEW, 'correction')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['matched_families'], 3)
        self.assertEqual(result['matched_measured_tasks'], {'previous': 3, 'active': 3})
        self.assertEqual(result['observed_trend'], 'lower_observed_first_pass')
        self.assertTrue(result['signals'])
        self.assertFalse(result['risk'])
        self.feedback(self.turn('new', NEW, key='one'), NEW, 'failure')
        self.assertTrue(publication_outcomes(self.db, self.config)('fixture', NEW, OLD)['risk'])

    def test_unrelated_source_profile_or_scope_never_supplies_a_predecessor(self):
        self.feedback(self.turn('good', OLD), OLD, 'success')
        for s in ('bad-a', 'bad-b'):
            self.feedback(self.turn(s, NEW), NEW, 'failure')
        for query in (
                "UPDATE outcome_reads SET source_id=? WHERE version=?",
                "UPDATE outcome_tasks SET profile_id=? WHERE id IN (SELECT task FROM outcome_attempts a "
                "JOIN outcome_reads r ON a.id=r.attempt WHERE r.version=?)",
                "UPDATE outcome_tasks SET scope_id=? WHERE id IN (SELECT task FROM outcome_attempts a "
                "JOIN outcome_reads r ON a.id=r.attempt WHERE r.version=?)"):
            with self.subTest(query=query):
                self.db.execute('SAVEPOINT move')
                self.db.execute(query, ('f' * 64, OLD))
                result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
                self.db.execute('ROLLBACK TO move')
                self.db.execute('RELEASE move')
                self.assertEqual((result['matched_families'], result['risk']), (0, False))

    def test_feedback_without_another_read_keeps_the_original_client(self):
        self.feedback(self.turn('confirmed', OLD), OLD, 'success')
        for session in ('wrong-a', 'wrong-b'):
            request = self.turn(session, NEW)
            self.feedback(request, NEW, 'failure')
            followup = super().turn(session + '-reply', NEW, bindings={})
            learning_journal.record(self.db, self.config, followup, facts={'journal': {'client': 'codex_cli'}})
            self.db.execute("""UPDATE outcome_attempts SET ordinal=2,
                            task=(SELECT task FROM outcome_attempts JOIN messages ON seq=answer_seq WHERE session=?)
                            WHERE answer_seq=(SELECT seq FROM messages WHERE session=? AND role='assistant')""",
                            (session, followup[1]))
        compared = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(compared['matched_measured_tasks'], {'previous': 1, 'active': 2})
        self.assertTrue(compared['risk'])

    def test_client_mix_does_not_change_the_direction_of_the_trend(self):
        # Both clients stay constant. Only their share of observations changes.
        for client, kind, before, now in (('codex_cli', 'success', 4, 1), ('opencode', 'failure', 1, 4)):
            for version, count in ((OLD, before), (NEW, now)):
                for index in range(count):
                    self.feedback(self.turn(f'{client}-{version[0]}-{index}', version, client=client), version, kind)
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['matched_first_pass_rate'], {'previous': .5, 'active': .5})
        self.assertEqual(result['observed_trend'], 'same_observed_first_pass')
        self.assertFalse(result['risk'])

    def direct_failure(self, session, client='codex_cli'):
        pair = self.turn(session, NEW, client=client)
        proof = {'provenance': 'native', 'case_id': 'rows', 'skill': 'fixture', 'version': NEW,
                 'input_hash': 'f' * 64, 'artifacts': {'result': 'a' * 64}, 'tool_event_hashes': ['1' * 64]}
        write_observation(self.db, *pair, 'check', 'failure', 'table', 'row',
                          bindings={'fixture': NEW}, case_id='rows', details={'proof': proof})

    def test_unknown_client_replay_is_still_one_direct_failure(self):
        self.direct_failure('one', 'codex')
        first = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.direct_failure('two', 'codex')
        replay = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual((replay['active']['measured_tasks'], replay['active']['loaded_turns']), (1, 2))
        self.assertEqual(first['signal_hash'], replay['signal_hash'])
        self.assertTrue(replay['risk'])

    def test_native_failure_survives_a_linked_retry_on_another_version(self):
        self.direct_failure('original')
        self.turn('retry', OLD)
        self.db.execute("""UPDATE outcome_attempts SET ordinal=2,
                        task=(SELECT task FROM outcome_attempts JOIN messages ON seq=answer_seq WHERE session='original')
                        WHERE answer_seq=(SELECT seq FROM messages WHERE session='retry' AND role='assistant')""")
        outcome = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(outcome['signals'], ['independently_checked_failure'])
        self.assertTrue(outcome['risk'])
        self.assertEqual(outcome['matched_families'], 0)

    def test_checked_input_aliases_cannot_create_a_second_problem(self):
        self.checked(self.turn('predecessor', OLD), OLD)
        for tag, literal, alias in [('a', 'common', 'first'), ('b', 'common', 'second'),
                                    ('c', 'third', 'second')]:
            pair = self.turn(tag, NEW)
            self.checked(pair, NEW, value=literal)
            self.db.execute("UPDATE task_checks SET receipt=json_set(receipt,'$.result.normalized_body',?) "
                            "WHERE session=?", (alias, tag))
            self.feedback(pair, NEW, 'correction')
        result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
        self.assertEqual(result['matched_measured_tasks'], {'previous': 1, 'active': 1})
        self.assertFalse(result['risk'])

    def test_mixed_and_comparable_copies_cannot_transfer_verdicts_in_either_order(self):
        for mixed_first in (True, False):
            with self.subTest(mixed_first=mixed_first):
                self.db.execute('SAVEPOINT copy')
                self.checked(self.turn('prior', OLD), OLD)
                for mixed in (mixed_first, not mixed_first):
                    if mixed:
                        request = self.turn('joint', NEW, task='both')
                        self.checked(request, NEW, value='shared', corrected=True)
                        self.turn('joint', NEW, client='codex_desktop', task='both', turn='second')
                    else:
                        self.checked(self.turn('separate', NEW), NEW, value='shared')
                self.checked(self.turn('another', NEW), NEW, value='other', corrected=True)
                result = publication_outcomes(self.db, self.config)('fixture', NEW, OLD)
                self.db.execute('ROLLBACK TO copy')
                self.db.execute('RELEASE copy')
                self.assertEqual(result['matched_measured_tasks'], {'previous': 1, 'active': 2})
                self.assertEqual(result['matched_first_pass_rate']['active'], .5)
                self.assertFalse(result['risk'])

    def test_checked_failure_needs_its_own_source_but_no_previous_client(self):
        self.direct_failure('direct', 'codex')
        compare = publication_outcomes(self.db, self.config)
        self.assertTrue(compare('fixture', NEW, None)['risk'])
        self.assertEqual(compare('fixture', NEW, OLD)['signals'], ['independently_checked_failure'])
        self.policy['detect_regressions'] = False
        self.assertFalse(publication_outcomes(self.db, self.config)('fixture', NEW, None)['risk'])
        self.policy['detect_regressions'] = True
        self.db.execute('UPDATE outcome_reads SET source_id=?', ('e' * 64,))
        self.assertFalse(publication_outcomes(self.db, self.config)('fixture', NEW, None)['risk'])

    def test_new_regression_reopens_an_audited_publication(self):
        old = self.turn('old', OLD)
        self.feedback(old, OLD, 'success')
        for session in ('new-failure-a', 'new-failure-b'):
            self.feedback(self.turn(session, NEW), NEW, 'failure')
        self.config.update(state=self.source.parent / 'state')
        self.config['automation'].update(improve=True, ab_before_apply=True)
        periodic = {'mode': 'improve', 'max_skills_per_batch': 1}
        event = {'event_id': 'candidate', 'created_at': 10, 'origin': 'scheduled',
                 'name': 'fixture', 'after_hash': NEW, 'before_hash': OLD, 'before_path': '/unused'}
        learning_periodic._ensure_review_state(self.db)
        self.db.execute("INSERT INTO learning_periodic_seen(event_id,evidence_hash,regressed) VALUES ('candidate','old',0)")
        group = {'target': str(self.source), 'events': [event]}
        with patch.object(learning_periodic, '_active_sources', return_value={'fixture': (group['target'], NEW)}), \
                patch.object(learning_periodic, 'list_pending_publications', return_value=[group]), \
                patch.object(learning_periodic, '_evidence', return_value=[]):
            plan, = learning_periodic._plans(self.config, self.db, periodic)
            self.assertTrue(plan['outcomes']['risk'])
            self.assertFalse(plan['outcome_only'])
            self.policy['reconsider_on_new_evidence'] = False
            self.assertEqual(learning_periodic._plans(self.config, self.db, periodic), [])

    def test_rollback_evidence_requires_a_protected_loss_without_active_advantage(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        live = root / 'fixture'
        live.mkdir()
        (live / 'SKILL.md').write_text('before', encoding='utf-8')
        before = tree_hash(live)
        latest = {'event_id': f'candidate:{NEW}', 'before_path': str(live),
                  'before_hash': before, 'after_hash': NEW, 'origin': 'scheduled'}
        self.policy['rollback_on_regression'] = True
        self.config.update(root=root, state=root / 'state', scope='project')
        plan = {'latest': latest, 'start': latest, 'name': 'fixture'}
        check = {'protected': True, 'deterministic': True, 'baseline_passes': 3, 'active_passes': 0}
        different_gain = {**check, 'baseline_passes': 0, 'active_passes': 3}
        comparisons = {'previous_skill': {'checks': [check, different_gain]}}
        entry = {'audit': {'codex': {'comparisons': comparisons}}}
        with patch('scripts.learning_candidates.rollback_candidate') as rollback:
            self.assertFalse(learning_periodic._regression_rollback(self.config, plan, entry, live, 3, lambda: None))
            rollback.assert_not_called()
        comparisons['previous_skill']['checks'] = [check]
        record = {'kind': 'revision', 'status': 'applied_checked', 'record_revision': 4,
                  'target_path': str(live), 'promotion': {'after_hash': NEW, 'before_hash': before}}
        with patch.object(learning_periodic, 'load_candidate', return_value=(record, live)), \
                patch('scripts.learning_candidates.rollback_candidate', return_value={'status': 'rolled_back'}) as rollback:
            self.config['skills'] = {'fixture': {'auto_apply': False}}
            self.assertFalse(learning_periodic._regression_rollback(self.config, plan, entry, live, 3, lambda: None))
            rollback.assert_not_called()
            self.config['skills']['fixture'].pop('auto_apply')
            receipt = learning_periodic.fingerprint([plan, entry])
            self.assertTrue(learning_periodic._regression_rollback(self.config, plan, entry, live, 3, lambda: None))
            rollback.assert_called_once_with(candidate_id='candidate', state_dir=self.config['state'],
                                             enrolled_source=live, expected_revision=4,
                                             require_directory_identity=True, periodic_audit=receipt)
        self.assertEqual(entry['restored_hash'], before)


class PeriodicLibraryTests(JournalFixture):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = self.root / 'state'
        self.config.update(root=self.root, state=self.state, scope='project', skills={})
        self.config.update(continuous_v1=True, sources=['sessions'])
        learning_journal_schema.ensure(self.db, self.config)
        self.config['automation'].update(periodic_review={'mode': 'improve'}, improve=True, auto_apply=True,
                                         ab_before_apply=True,
                                         cases={}, harnesses={'codex': {'model': 'test-model'}})
        self.policy.update(semantic_grouping=True, merge_covered_skills=False)
        self.environment = {'server_version': 'test-runtime', 'background': False, 'plugins': [],
                            'configuration_fingerprint': 'fixture', 'controlled': True}
        self.fail_quality = lambda prompt: False
        self.fail_selection = lambda prompt, skill: False
        self.selection_fixtures = {}
        self.on_selection = lambda prompt: None
        self.quality_calls = self.enterContext(patch.object(learning_script_ab, 'run_model',
                                                           side_effect=self.run_quality_model))
        self.selection_calls = self.enterContext(patch.object(run_eval, 'run_model',
                                                             side_effect=self.run_selection_model))
        self.enterContext(patch.object(learning_worker, 'approved_runner', return_value=nullcontext()))
        self.enterContext(patch.object(learning_merge_evaluation, 'approved_runner', return_value=nullcontext()))
        self.catalog = self.enterContext(patch('scripts.learning_candidates.native_catalog_probe'))
        self.catalog.return_value.side_effect = lambda path, **_: {'path': str(path), 'hash': tree_hash(path)}
        self.original = self.skill('unused-duplicate')
        self.replacement = self.skill('checked-alternative')
        self.source = self.original.relative_to(self.root).as_posix()
        self.replacement_version = tree_hash(self.replacement)
        self.checked(self.bound_turn('alternative', self.replacement_version, self.replacement.name),
                     self.replacement_version, self.replacement.name)
        self.record_publication()

    def bound_turn(self, session, version, name='fixture', **kwargs):
        pair = super().turn(session, version, name, **kwargs)
        path = self.root / self.config['skills'][name]['source'] / 'SKILL.md'
        learning_journal.record(self.db, self.config, pair, bindings={name: version},
                                loaded=[{'path': str(path), 'snapshot_hash': version, 'hash': 'c' * 64}],
                                facts={'journal': {'client': 'codex_cli', 'started_at_ms': 20000,
                                                   'finished_at_ms': 21000}})
        return pair

    def publication_catalog(self):
        from scripts.learning_candidates import verify_catalog

        def loaded(path, *, harness):
            return {'harness': harness, 'path': str(path), 'hash': tree_hash(path)}

        return verify_catalog(self.original, harness='codex', catalog_probe=loaded)

    def record_publication(self):
        from scripts import learning_publications

        self.record = self.state / 'candidates' / 'automatic' / 'candidate.json'
        version = tree_hash(self.original)
        record = {
            'id': 'automatic', 'name': self.original.name, 'kind': 'new',
            'status': 'applied_checked', 'candidate_hash': version,
            'candidate_modes': tree_modes(self.original), 'target_path': str(self.original), 'created_at': 10,
            'catalog': self.publication_catalog(),
            'promotion': {'created': True, 'source': str(self.original), 'after_hash': version, 'timestamp': 10,
                          'directory_identity': directory_identity(self.original)},
        }
        with patch.object(learning_publications.time, 'time', return_value=10):
            learning_publications.record_publication(self.state, record, origin='scheduled')
        write_json(self.record, record)

    def skill(self, name):
        path = self.root / '.agents' / 'skills' / name
        path.mkdir(parents=True)
        (path / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: Check synthetic records.\n---\n'
                                     '\nRead the input and verify its output using the local project check.\n',
                                     encoding='utf-8')
        self.config['skills'][name] = {'source': path.relative_to(self.root).as_posix()}
        return path

    def approve(self, *skills, shared_prompt=None, close_negatives=True):
        cases = self.config['automation']['cases']
        for skill in skills:
            choices = cases[skill.name] = {}
            for phase in ('train', 'holdout'):
                path = self.root / 'approved' / f'{skill.name}-{phase}.json'
                prompt = f'Create a report for {skill.name} on the {phase} input.'
                if shared_prompt and (skill.name, phase) in shared_prompt:
                    prompt = shared_prompt[skill.name, phase]
                entry = {'id': f'{skill.name}-{phase}', 'prompt': prompt,
                         'expectations': ['Complete report'],
                         'checks': [{'text': 'Complete report', 'type': 'contains', 'file': '_response.txt',
                                     'value': 'approved report'}]}
                if close_negatives:
                    entry['trigger_negatives'] = [f'Define reporting vocabulary for {skill.name} in {phase}.']
                write_json(path, {'evals': [entry]})
                choices[phase] = path.relative_to(self.root).as_posix()
        self.config['automation_inputs'] = automation_approval(self.config)

    def run_quality_model(self, prompt, output, model, **kwargs):
        output.mkdir(parents=True)
        write_json(output / 'request.json', {'mode': kwargs['mode'], 'operation': kwargs['operation'],
                                            'text_only': kwargs['text_only'], 'attach_skill': kwargs['attach'],
                                            'permissions': [{'action': '*', 'resource': '*', 'effect': 'deny'}]})
        write_json(output / 'messages.json', [])
        write_json(output / 'response.txt', {'answer': 'failed' if self.fail_quality(prompt) else 'approved report',
                                             'artifacts': []})
        return {'status': 'completed', 'attached': False, 'environment': self.environment}

    def run_selection_model(self, prompt, output, model, **kwargs):
        self.on_selection(prompt)
        entry = kwargs['skill']
        self.assertEqual([path.name for path in entry.iterdir()], ['SKILL.md'])
        self.assertEqual(tree_hash(entry), kwargs['expected_entry_hash'])
        self.assertNotIn('verify its output', (entry / 'SKILL.md').read_text())
        self.assertEqual(self.selection_fixtures.get(prompt, {}), kwargs['expected_fixtures'])
        output.mkdir(parents=True)
        triggered = prompt.startswith('Create a report')
        if self.fail_selection(prompt, kwargs['skill'].name):
            triggered = not triggered
        return {'status': 'completed', 'triggered': triggered, 'harness': kwargs['harness'],
                'environment': self.environment}

    def maintain(self):
        return learning_library.maintain(self.config, self.db, guard=lambda: None, now=200000)

    def allow_pair(self):
        self.approve(self.original, self.replacement)
        self.policy['archive_unused_after_days'] = 1

    def recommend_only(self):
        report = self.maintain()
        self.assertTrue(report['recommendations'])
        self.assertEqual(report['automatic_archives'], [])
        self.assertTrue(self.original.is_dir())
        self.quality_calls.assert_not_called()
        self.selection_calls.assert_not_called()
        return report

    def test_curator_disabled_skips_the_pass_even_when_called_directly(self):
        self.allow_pair()
        self.policy['curator'] = False
        report = self.maintain()
        self.assertEqual(report['status'], 'disabled')
        self.assertTrue(self.original.is_dir())
        self.quality_calls.assert_not_called()

    def test_each_withdrawn_grant_prevents_evaluation(self):
        self.allow_pair()
        for grant in ('comparison', 'publication', 'capture', 'background'):
            with self.subTest(grant=grant), patch.dict(self.config, learning_permissions={grant: False}):
                self.recommend_only()
        with patch.dict(self.config['automation'], permissions={'comparison': False}):
            self.recommend_only()

    def test_capture_gaps_do_not_prove_non_use(self):
        self.allow_pair()
        with patch.dict(self.config, sources=[]):
            report = self.recommend_only()
            self.assertEqual(report['observation']['status'], 'disabled')
        self.db.execute('DELETE FROM outcome_attempts')
        report = self.recommend_only()
        self.assertEqual(report['observation']['status'], 'unobserved')

    def test_only_activity_after_publication_can_support_removing_a_duplicate(self):
        self.allow_pair()
        for start, end in [(None, None), (1000, 9000), (10000, 11000), (20000, None), (300000000, 300001000)]:
            with self.subTest(start=start):
                self.db.execute("UPDATE outcome_attempts SET started_at_ms=?,finished_at_ms=?", (start, end))
                self.recommend_only()

    def test_timing_of_a_separate_unchecked_turn_cannot_refresh_an_old_pass(self):
        self.allow_pair()
        self.db.execute('UPDATE outcome_attempts SET started_at_ms=1000,finished_at_ms=2000')
        self.bound_turn('other', self.replacement_version, self.replacement.name)
        self.recommend_only()

    def test_read_without_a_snapshot_still_protects_the_source(self):
        self.allow_pair()
        self.bound_turn('unresolved', tree_hash(self.original), self.original.name)
        self.db.execute("UPDATE messages SET bindings='{}' WHERE session='unresolved'")
        self.db.execute("UPDATE outcome_reads SET version=NULL,basis='missing' WHERE skill=?", (self.original.name,))
        self.recommend_only()

    def test_checked_pass_does_not_override_an_open_problem_on_the_replacement(self):
        self.allow_pair()
        name, version = self.replacement.name, self.replacement_version
        self.checked(self.bound_turn('other', version, name), version, name, value='two', corrected=True)
        report = self.recommend_only()
        item, = [r for r in report['inventory'] if r['name'] == name]
        problem, = item['problems']
        self.assertEqual((problem['state'], problem['version']), ('monitoring', version))
        self.assertTrue(problem['problem_id'])
        self.assertNotIn('evidence', problem)
        self.assertTrue(any(r['action'] == 'review_instructions' for r in report['recommendations']))
        self.db.execute("DELETE FROM task_checks WHERE session='other'")
        self.assertEqual(len(self.maintain()['automatic_archives']), 1)

    def test_one_checked_failure_prevents_replacement_despite_a_success(self):
        self.allow_pair()
        name, version = self.replacement.name, self.replacement_version
        pair = self.bound_turn('failed', version, name)
        proof = {'provenance': 'native', 'case_id': 'invoice', 'input_hash': '8' * 64, 'artifacts': {'a': 'c' * 64},
                 'tool_event_hashes': ['d' * 64], 'skill': name, 'version': version}
        write_observation(self.db, *pair, 'check', 'failure', name, 'separate', case_id='invoice',
                          bindings={name: version}, excerpt='A missing row.', details={'proof': proof})
        report = self.recommend_only()
        item, = [r for r in report['inventory'] if r['name'] == name]
        self.assertEqual(item['problems'][0]['state'], 'confirmed')

    def test_name_conflict_blocks_every_pair_in_the_group(self):
        import shutil

        self.allow_pair()
        shutil.copytree(self.replacement, self.root / '.codex' / 'skills' / self.replacement.name)
        report = self.recommend_only()
        self.assertTrue(any(r['action'] == 'investigate_catalog_collision' for r in report['recommendations']))

    def test_incomplete_or_unconfirmed_origin_is_not_automatic_lineage(self):
        self.allow_pair()
        saved = self.record.read_text()
        for section, key, value in [('catalog', 'target_hash', '0' * 64), ('publication', 'active', False),
                                    ('publication', 'origin', 'unknown'), ('publication', 'confirmed_at', None),
                                    ('publication', 'origin', 'strict'), ('publication', 'origin', []),
                                    ('promotion', 'pending', True), ('publication', 'event_id', 'other')]:
            with self.subTest(field=key):
                record = json.loads(saved)
                record[section][key] = value
                write_json(self.record, record)
                self.recommend_only()

    def test_catalog_receipt_must_include_exact_target_and_loaded_version(self):
        record = json.loads(self.record.read_text())
        for field in ('target_path', 'loaded_path', 'target_hash', 'loaded_hash'):
            for missing in (True, False):
                with self.subTest(field=field, missing=missing), patch.dict(record['catalog']):
                    if missing:
                        del record['catalog'][field]
                    else:
                        record['catalog'][field] = 'other'
                    write_json(self.record, record)
                    publication, = learning_curator._candidate_provenance(self.root, self.state)
                    self.assertIsNone(publication['automatic_confirmed_ms'])

    def test_only_automatic_exchanges_can_confirm_publication_origins(self):
        record = json.loads(self.record.read_text())

        def proof():
            return learning_curator._automatic_publication(
                record, self.state, str(self.original), record['candidate_hash'])

        for origin, outcome in (('scheduled', 'applied_checked'), ('periodic', 'applied_verified'),
                                ('reflect', 'applied_checked'), ('early', 'applied_checked'),
                                ('strict', 'applied_verified')):
            record['publication']['origin'] = origin
            record['status'] = outcome
            with self.subTest(origin=origin):
                self.assertEqual(proof(), (10000, True))
            for change in ({'manual_adoption': True}, {'directory_identity': None},
                           {'directory_identity': {'device': False, 'inode': 42}}):
                with self.subTest(origin=origin, change=change), patch.dict(record['promotion'], change):
                    self.assertEqual(proof(), (None, False))

    def test_reflect_creation_and_verified_revision_archive_and_restore_together(self):
        from scripts import learning_promotion, learning_publications

        proposal = self.state / 'proposal'
        proposal.mkdir()
        source = self.original / 'SKILL.md'
        (proposal / 'SKILL.md').write_text(source.read_text())
        source.write_text(source.read_text() + '\nKeep the owner label.\n')
        self.record_publication()
        first = json.loads(self.record.read_text())
        with patch.object(learning_publications.time, 'time', return_value=11):
            promotion = learning_promotion.promote(
                self.original, proposal, first['candidate_hash'], self.state / 'promotion' / 'revision',
                track_directory_identity=True)
            version = tree_hash(self.original)
            revision = {
                'id': 'revision', 'name': self.original.name, 'kind': 'revision', 'created_at': 11,
                'status': 'applied_verified', 'promotion': promotion, 'target_path': str(self.original),
                'source_path': str(self.original), 'source_hash': first['candidate_hash'],
                'candidate_hash': version, 'candidate_modes': tree_modes(self.original),
                'catalog': self.publication_catalog(),
            }
            learning_publications.record_publication(self.state, revision, origin='strict')
        write_json(self.state / 'candidates' / 'revision' / 'candidate.json', revision)
        self.assertNotEqual(first['promotion']['directory_identity'], promotion['directory_identity'])
        self.allow_pair()
        for origin in ('manual', 'strict'):
            with self.subTest(ancestor=origin):
                first['publication']['origin'] = origin
                write_json(self.record, first)
                self.recommend_only()
        first['publication']['origin'] = 'early'
        write_json(self.record, first)
        archives = self.maintain()['automatic_archives']
        self.assertEqual(len(archives), 1)
        entry, = archives
        learning_curator.dispatch('restore', root=self.root, archive_id=entry['archive_id'], state_dir=self.state)
        self.assertEqual((tree_hash(self.original), tree_modes(self.original)), (version, revision['candidate_modes']))
        self.assertEqual(self.maintain()['automatic_archives'], [])

    def test_old_scheduled_receipt_requires_the_real_publication_snapshot(self):
        self.allow_pair()
        frozen = Path(json.loads(self.record.read_text())['publication']['after_path'])
        (frozen / 'SKILL.md').write_text('Snapshot no longer matches.')
        self.recommend_only()

    def test_recheck_revoked_publication_after_evaluation(self):
        self.allow_pair()

        def during(_):
            row = json.loads(self.record.read_text())
            row['publication']['active'] = False
            write_json(self.record, row)

        self.on_selection = during
        report = self.maintain()
        self.assertTrue(self.selection_calls.called)
        self.assertFalse(report['automatic_archives'])
        self.assertTrue(self.original.is_dir())

    def test_late_problem_during_evaluation_leaves_both_packages_in_place(self):
        self.allow_pair()

        def during(_):
            self.on_selection = lambda prompt: None
            name, version = self.replacement.name, self.replacement_version
            self.checked(self.bound_turn('other', version, name), version, name, value='two', corrected=True)

        self.on_selection = during
        report = self.maintain()
        self.assertTrue(self.selection_calls.called)
        self.assertFalse(report['automatic_archives'])
        self.assertTrue(self.original.is_dir())

    def test_catalog_failure_reverses_the_move_and_clears_preparation(self):
        self.allow_pair()
        original = tree_hash(self.original), tree_modes(self.original)
        seen = []

        def unavailable(path, **_):
            seen.append((path, self.original.exists()))
            raise RuntimeError('Catalog unavailable.')

        self.catalog.return_value.side_effect = unavailable
        report = self.maintain()
        self.assertEqual(seen, [(self.replacement, False)])
        self.assertFalse(report['automatic_archives'])
        self.assertEqual(report['merge_evaluations'][0]['status'], 'blocked')
        self.assertEqual((tree_hash(self.original), tree_modes(self.original)), original)
        self.assertEqual(learning_curator._manifest(self.root)[1]['archives'], {})

    def assert_probe_change_reverses_move(self, change):
        packages = self.original, self.replacement
        before = [(tree_hash(p), tree_modes(p)) for p in packages]
        probe = self.catalog.return_value.side_effect

        def during_probe(path, **kwargs):
            self.assertFalse(self.original.exists())
            change()
            return probe(path, **kwargs)

        self.catalog.return_value.side_effect = during_probe
        try:
            report = self.maintain()
        finally:
            self.catalog.return_value.side_effect = probe
        self.assertEqual(len(report['automatic_archives']), 0)
        attempt, = report['merge_evaluations']
        self.assertEqual(attempt['status'], 'blocked')
        self.assertEqual([(tree_hash(p), tree_modes(p)) for p in packages], before)
        self.assertEqual(learning_curator._manifest(self.root)[1]['archives'], {})
        return attempt['blocked_reason']

    def test_catalog_probe_rechecks_per_skill_datasets_and_fixtures_for_both_roles(self):
        self.allow_pair()
        cases = self.config['automation']['cases']
        train = self.root / cases[self.original.name]['train']
        holdout = self.root / cases[self.replacement.name]['holdout']
        fixture = self.root / 'approved' / 'source.txt'
        fixture.write_bytes(b'Approved training input')
        data = json.loads(train.read_bytes())
        case, = data['evals']
        case['files'] = [str(fixture)]
        self.selection_fixtures[case['prompt']] = {fixture.name: digest(fixture)}
        write_json(train, data)
        for package in self.original, self.replacement:
            self.config['skills'][package.name].update(cases.pop(package.name))
        self.config['automation_inputs'] = automation_approval(self.config)
        self.config['approval'] = learning.approval_inputs(self.config)

        for path in train, holdout, fixture:
            original = path.read_bytes()
            changed = b'X' + original[1:] if path == fixture else original + b' '
            reason = self.assert_probe_change_reverses_move(lambda: path.write_bytes(changed))
            self.assertIn('approved input changed', reason, path.name)
            path.write_bytes(original)
        self.assertEqual(len(self.maintain()['automatic_archives']), 1)

    def test_curator_evidence_rechecks_the_parent_directory_after_reading(self):
        directory = self.root / 'approved'
        directory.mkdir()
        path = directory / 'data.txt'
        path.write_bytes(b'Approved data')
        saved = self.root / 'prior'
        calculate = learning_merge_evaluation._stream_digest

        def relocated(stream, size):
            directory.rename(saved)
            directory.symlink_to(saved, target_is_directory=True)
            return calculate(stream, size)

        with patch.object(learning_merge_evaluation, '_stream_digest', relocated):
            with self.assertRaises(OSError):
                learning_merge_evaluation._evidence_digest(path)
        with self.assertRaises(OSError):
            learning_merge_evaluation._evidence_digest(path)

    def test_curator_evidence_rejects_growth_before_reading_again(self):
        path = self.root / 'input.txt'
        path.write_bytes(b'Approved data')
        _, size = learning_merge_evaluation._evidence_digest(path)
        path.write_bytes(b'Longer replacement data')
        with patch.object(learning_merge_evaluation, '_stream_digest') as read:
            with self.assertRaisesRegex(ValueError, 'changed size'):
                learning_merge_evaluation._evidence_digest(path, size)
            read.assert_not_called()

    def test_catalog_probe_rechecks_the_exact_reports_in_the_prepared_archive(self):
        self.allow_pair()

        def prepared_report(arm):
            entry, = learning_curator._manifest(self.root)[1]['archives'].values()
            self.assertEqual(entry['status'], 'prepared')
            reports = entry['verification']['reports']
            path = next(Path(p) for p in reports if Path(p).parent.name == arm)
            self.assertEqual(digest(path), reports[str(path)])
            return path

        def alter_quality():
            path = prepared_report('quality')
            data = path.read_bytes()
            path.write_bytes(b'X' + data[1:])

        reason = self.assert_probe_change_reverses_move(alter_quality)
        self.assertIn('evaluation receipt changed', reason)
        self.assert_probe_change_reverses_move(lambda: prepared_report('selection_before').unlink())
        self.assert_probe_change_reverses_move(lambda: prepared_report('selection_after').write_bytes(b''))
        entry, = self.maintain()['automatic_archives']
        for path, expected in entry['verification']['reports'].items():
            self.assertEqual(digest(path), expected)

    def test_curator_reports_share_the_real_state_root_with_a_linked_ancestor(self):
        self.allow_pair()
        alias = Path(self.enterContext(TemporaryDirectory())).resolve() / 'linked-share'
        alias.symlink_to(self.state.parent, target_is_directory=True)
        self.config['state'] = alias / self.state.name
        entry, = self.maintain()['automatic_archives']
        reports = entry['verification']['reports']
        self.assertTrue(reports)
        for path, expected in reports.items():
            self.assertTrue(Path(path).is_relative_to(self.state))
            self.assertEqual(digest(path), expected)
        learning_curator.dispatch('restore', root=self.root, archive_id=entry['archive_id'],
                                  state_dir=self.config['state'])
        self.assertTrue(self.original.is_dir())

    def test_curator_rejects_a_link_inside_the_report_tree_before_evaluation(self):
        self.allow_pair()
        other = self.root / 'other'
        other.mkdir()
        (self.state / 'periodic-reviews').symlink_to(other, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'curator_symlink_denied'):
            self.maintain()
        self.assertEqual(list(other.iterdir()), [])
        self.quality_calls.assert_not_called()
        self.selection_calls.assert_not_called()
        self.assertTrue(self.original.is_dir())

    def test_replacement_is_bound_to_the_actual_post_move_catalog(self):
        for package in self.original, self.replacement:
            path = package / 'references' / 'rules.md'
            path.parent.mkdir()
            path.write_bytes(b'Exactly this rule.\n')
            path.chmod(0o640)
        self.record_publication()
        version = tree_hash(self.replacement)
        self.checked(self.bound_turn('updated', version, self.replacement.name), version, self.replacement.name)
        self.allow_pair()
        before = tree_hash(self.original), tree_modes(self.original)
        report = self.maintain()
        entry, = report['automatic_archives']
        self.assertIn('catalog', entry['verification'])
        self.assertTrue(entry['verification']['catalog']['verified'])
        self.assertEqual(entry['verification']['catalog']['target_hash'], version)
        learning_curator.dispatch('restore', root=self.root, archive_id=entry['archive_id'], state_dir=self.state)
        self.assertEqual((tree_hash(self.original), tree_modes(self.original)), before)
        self.assertEqual((self.original / 'references' / 'rules.md').stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.maintain()['automatic_archives'], [])

    def test_owner_restore_interrupted_after_rename_does_not_repeat_the_archive(self):
        self.allow_pair()
        entry, = self.maintain()['automatic_archives']
        with (patch.object(learning_curator, '_atomic_json', side_effect=OSError('Interrupted save')),
              self.assertRaises(OSError)):
            learning_curator.dispatch('restore', root=self.root, archive_id=entry['archive_id'], state_dir=self.state)
        self.assertTrue(self.original.is_dir())
        calls = self.quality_calls.call_count
        report = self.maintain()
        self.assertFalse(report['automatic_archives'])
        self.assertEqual(self.quality_calls.call_count, calls)
        self.assertEqual((tree_hash(self.original), tree_modes(self.original)), (entry['sha256'], entry['modes']))

    def test_owner_can_recover_a_prepared_move_without_another_automatic_archive(self):
        self.allow_pair()
        save = learning_curator._atomic_json

        def stop(path, data):
            if any(e['status'] == 'archived' for e in data['archives'].values()):
                raise OSError('Interrupted after catalog verification')
            save(path, data)

        with patch.object(learning_curator, '_atomic_json', side_effect=stop):
            report = self.maintain()
        self.assertEqual(report['merge_evaluations'][0]['status'], 'blocked')
        entry, = learning_curator._manifest(self.root)[1]['archives'].values()
        self.assertEqual(entry['status'], 'prepared')
        self.assertFalse(self.original.exists())
        learning_curator.dispatch('restore', root=self.root, archive_id=entry['archive_id'], state_dir=self.state)
        self.assertEqual(self.maintain()['automatic_archives'], [])
        self.assertEqual((tree_hash(self.original), tree_modes(self.original)), (entry['sha256'], entry['modes']))

    def test_repair_states_are_reported_for_the_exact_version_without_new_trials(self):
        from tests.test_learning_repair_history import RepairHistoryFixture

        scenario = RepairHistoryFixture()
        self.addCleanup(scenario.doCleanups)
        scenario.setUp()

        def states():
            report = learning_library.maintain(scenario.config, scenario.db, guard=self.fail)
            self.assertFalse(report['merge_evaluations'])
            item, = report['inventory']
            self.assertIn('problems', item)
            self.assertTrue(all(p['version'] == item['version'] for p in item['problems']))
            return {p['state'] for p in item['problems']}

        self.assertEqual(states(), {'awaiting_use'})
        scenario.checked('fresh')
        self.assertEqual(states(), {'observed'})
        scenario.checked('other', 'correction')
        self.assertEqual(states(), {'recurring', 'monitoring'})
        scenario.checked('next', 'correction')
        self.assertEqual(states(), {'recurring', 'confirmed'})
        scenario.fixture.manifest.write_text(scenario.fixture.manifest.read_text() + 'Owner edit.\n')
        self.assertFalse(states())

    def test_other_version_use_is_protected_but_not_reported_as_a_current_load(self):
        self.allow_pair()
        self.bound_turn('prior', OLD, self.original.name)
        report = self.recommend_only()
        item, = [r for r in report['inventory'] if r['name'] == self.original.name]
        self.assertIn('use_on_other_or_unresolved_version', item['usage_reasons'])

    def detach_full_pass(self):
        changed = self.db.execute("""UPDATE outcome_reads SET source_id='other'
            WHERE attempt IN (SELECT a.id FROM outcome_attempts a JOIN messages m ON m.seq=a.answer_seq
                              WHERE m.session='full')""")
        self.assertEqual(changed.rowcount, 1)

    def test_partial_use_does_not_refresh_a_full_match_from_before_publication(self):
        self.covered_pair()
        changed = self.db.execute("""UPDATE outcome_attempts SET started_at_ms=1000,finished_at_ms=2000
            WHERE answer_seq IN (SELECT seq FROM messages WHERE session='full' AND role='assistant')""")
        self.assertEqual(changed.rowcount, 1)
        self.recommend_only()

    def test_partial_use_does_not_supply_the_source_of_an_unbound_full_match(self):
        self.covered_pair()
        self.detach_full_pass()
        self.recommend_only()

    def during_catalog(self, change):
        expected = tree_hash(self.original), tree_modes(self.original)

        def probe(path, **_):
            self.assertFalse(self.original.exists())
            change()
            return {'path': str(path), 'hash': tree_hash(path)}

        self.catalog.return_value.side_effect = probe
        report = self.maintain()
        self.catalog.return_value.assert_called_once()
        self.assertEqual(report['automatic_archives'], [])
        self.assertEqual(report['merge_evaluations'][0]['status'], 'blocked')
        self.assertEqual((tree_hash(self.original), tree_modes(self.original)), expected)
        self.assertEqual(learning_curator._manifest(self.root)[1]['archives'], {})

    def test_withdrawing_the_full_match_during_catalog_verification_restores_both_skills(self):
        self.covered_pair()
        self.during_catalog(self.detach_full_pass)

    def test_late_problem_during_catalog_verification_restores_both_skills(self):
        self.allow_pair()
        name, version = self.replacement.name, self.replacement_version

        def correct():
            self.checked(self.bound_turn('late', version, name), version, name, value='two', corrected=True)

        self.during_catalog(correct)

    def test_late_source_use_during_catalog_verification_restores_both_skills(self):
        self.allow_pair()
        version = tree_hash(self.original)
        self.during_catalog(lambda: self.turn('late', version, self.original.name))

    def test_new_owner_protection_during_catalog_verification_restores_both_skills(self):
        self.allow_pair()
        self.during_catalog(lambda: self.config['skills'][self.original.name].update(protect_from_archive=True))

    def test_new_pause_during_catalog_verification_restores_both_skills(self):
        self.allow_pair()
        self.during_catalog(lambda: self.config['automation'].update(auto_apply=False))

    def test_an_unrelated_load_during_catalog_verification_does_not_block_archival(self):
        self.allow_pair()

        def unrelated(path, **_):
            self.turn('late', 'e' * 64, 'other')
            return {'path': str(path), 'hash': tree_hash(path)}

        self.catalog.return_value.side_effect = unrelated
        self.assertEqual(1, len(self.maintain()['automatic_archives']))
        self.catalog.return_value.assert_called_once()

    def test_withdrawing_publication_during_catalog_verification_restores_both_skills(self):
        self.allow_pair()

        def revoke():
            record = json.loads(self.record.read_text())
            record['publication']['active'] = False
            write_json(self.record, record)

        self.during_catalog(revoke)

    def replace_with_identical_directory(self, path):
        import shutil

        saved = self.state / 'previous-directory'
        path.rename(saved)
        shutil.copytree(saved, path)
        self.assertEqual((tree_hash(path), tree_modes(path)), (tree_hash(saved), tree_modes(saved)))
        self.assertNotEqual(directory_identity(saved), directory_identity(path))

    def test_manual_directory_copy_is_protected_before_comparison(self):
        self.allow_pair()
        self.replace_with_identical_directory(self.original)
        self.recommend_only()

    def test_directory_copy_during_catalog_verification_prevents_finalization(self):
        self.allow_pair()

        def replace_moved_skill():
            entry, = learning_curator._manifest(self.root)[1]['archives'].values()
            self.replace_with_identical_directory(self.root / entry['archived_path'])

        self.during_catalog(replace_moved_skill)

    def test_linked_snapshot_parents_stop_before_reading_contents(self):
        self.allow_pair()
        snapshot = Path(json.loads(self.record.read_text())['publication']['after_path'])
        snapshots = self.state / 'publications' / 'snapshots'
        for directory in (snapshots.parent, snapshots, snapshot.parent):
            with self.subTest(directory=directory.name):
                # Even a bundle redirected within the snapshot tree is not the saved path.
                destination = snapshots if directory == snapshot.parent else self.root
                saved = directory.rename(destination / 'relocated')
                directory.symlink_to(saved, target_is_directory=True)
                try:
                    with patch('scripts.learning_promotion._matches_tree') as match:
                        publication, = learning_curator._candidate_provenance(self.root, self.state)
                        match.assert_not_called()
                    self.assertFalse(publication['snapshot_verified'])
                    self.recommend_only()
                finally:
                    directory.unlink()
                    saved.rename(directory)

    def test_redirected_snapshot_during_catalog_verification_reverses_the_move(self):
        self.allow_pair()

        def redirect():
            snapshots = self.state / 'publications' / 'snapshots'
            saved = snapshots.rename(self.root / 'relocated')
            snapshots.symlink_to(saved, target_is_directory=True)

        self.during_catalog(redirect)

    def test_changed_publication_snapshot_during_catalog_verification_restores_both_skills(self):
        self.allow_pair()
        snapshot = Path(json.loads(self.record.read_text())['publication']['after_path'])
        self.during_catalog(lambda: (snapshot / 'SKILL.md').write_text('Snapshot changed.'))

    def test_package_containing_an_approved_dataset_stops_before_comparison(self):
        self.allow_pair()
        cases = self.config['automation']['cases'][self.original.name]
        payload = (self.root / cases['train']).read_bytes()
        for package in self.original, self.replacement:
            (package / 'evals').mkdir()
            (package / 'evals' / 'training.json').write_bytes(payload)
        self.record_publication()
        version = tree_hash(self.replacement)
        self.checked(self.bound_turn('updated', version, self.replacement.name), version, self.replacement.name)
        cases['train'] = f'{self.source}/evals/training.json'
        self.config['automation_inputs'] = automation_approval(self.config)
        report = self.recommend_only()
        original = next(row for row in report['inventory'] if row['source'] == self.source)
        self.assertIn('contains_approved_evaluation_input', original['archive_blockers'])
        self.catalog.assert_not_called()

    def test_approved_inputs_for_other_skills_also_protect_the_path(self):
        self.allow_pair()
        self.config['automation']['ab_before_apply'] = False
        for field, data in (
            ('approval', {'other': {'datasets': {'train': {'path': f'{self.source}/SKILL.md'}}}}),
            ('approval', {'other': {'fixtures': [{'path': f'{self.source}/SKILL.md'}]}}),
            ('automation_inputs', {'cases': {'other': {'holdout': {
                'path': 'cases/holdout.json', 'fixtures': {f'{self.source}/SKILL.md': 'verified'}}}}}),
        ):
            with self.subTest(section=field, approved=data), patch.dict(self.config, {field: data}):
                report = self.recommend_only()
                original = next(row for row in report['inventory'] if row['source'] == self.source)
                self.assertIn('contains_approved_evaluation_input', original['archive_blockers'])

    def test_no_background_comparisons_or_archival_when_ab_is_off(self):
        self.approve(self.original, self.replacement)
        self.policy.update(archive_unused_after_days=1, merge_covered_skills=True)
        self.config['automation']['ab_before_apply'] = False
        report = self.maintain()
        self.assertFalse(report['automatic_archives'])
        self.assertFalse(report['consolidations'])
        self.assertTrue(self.original.is_dir())
        self.quality_calls.assert_not_called()
        self.selection_calls.assert_not_called()

    def test_recommendation_is_automatic_and_archive_requires_explicit_policy(self):
        report = self.maintain()
        self.assertEqual([row['action'] for row in report['recommendations']], ['consider_merge'])
        self.assertTrue(self.original.is_dir())
        self.policy['archive_unused_after_days'] = 1
        self.assertEqual([], self.maintain()['automatic_archives'])
        self.quality_calls.assert_not_called()
        self.approve(self.original, self.replacement)
        verified = self.maintain()
        entry, = verified['automatic_archives']
        self.assertEqual([], verified['consolidations'])
        self.assertEqual('passed', verified['merge_evaluations'][0]['status'])
        self.assertEqual(12, len(entry['verification']['reports']))
        self.assertEqual(36, self.quality_calls.call_count)
        self.assertEqual(48, self.selection_calls.call_count)
        self.assertFalse(self.original.exists())
        self.assertEqual(entry['reason'], 'unused_exact_duplicate_with_checked_replacement')
        learning_curator.dispatch('restore', root=self.root, archive_id=entry['archive_id'], state_dir=self.state)
        self.assertEqual(self.maintain()['automatic_archives'], [])
        self.assertEqual(tree_hash(self.original), entry['sha256'])

    def covered_pair(self):
        from scripts import learning_reflection, learning_task_review

        source = self.original / 'SKILL.md'
        source.write_text(source.read_text() + (
            '\n1. Group the records by category and sort each group by date.\n'
            '2. Compare the source and output counts for each category and flag missing records.\n'
            '3. Record the rows with duplicate keys and preserve them for manual review.\n'
            '4. Attach the reconciliation table and the duplicate list to the final report.\n'
        ))
        self.record_publication()
        target = self.replacement / 'SKILL.md'
        target.write_text(source.read_text().replace(f'name: {self.original.name}\n',
                                                    f'name: {self.replacement.name}\n')
                          + '\n## More checks\n\nVerify totals for each group.\n')
        version = tree_hash(self.replacement)
        name = self.replacement.name
        self.policy.update(archive_unused_after_days=1)
        self.checked(self.bound_turn('partial', version, name), version, name)
        self.assertEqual([], self.maintain()['consolidations'])
        self.policy['merge_covered_skills'] = True
        self.db.executescript(learning_reflection.SCHEMA)
        answer = 'Groups and dates sorted, counts reconciled, table and duplicates attached.'
        receipts = {}
        with patch.object(Path, 'home', return_value=self.root):
            catalog, _, _ = learning_reflection._catalog(
                self.config, {name: version}, [{'request': 'Reconcile the records.', 'answer': answer}],
                tasks=True, only_bound=True, source_receipts=receipts)
        self.assertEqual({name: (self.replacement, version)}, receipts)
        body = learning_library._content(self.root, {'source': self.source})[2]
        self.assertGreater(len(body), 350)

        def record_use(session, instruction):
            write_observation(self.db, 'codex', session, 'first', 'reflect', 'task', name, 'test',
                              bindings={name: version}, excerpt='', details={'answer': answer})
            row = self.db.execute("SELECT * FROM observations WHERE kind='task' AND session=?",
                                  (session,)).fetchone()
            uses = learning_task_review.instruction_use(
                [{'id': row['id'], 'skill': name, 'version': version, 'answer': answer}],
                catalog, [{'source_id': row['id'], 'instruction': instruction, 'outcome': answer}], receipts)
            learning_reflection._persist(self.db, session, 'test', [row], {'inferred_instruction_use': uses})
            return uses

        self.approve(self.original, self.replacement)
        self.assertEqual(1, len(record_use('partial', body[:350])))
        self.assertEqual([], self.maintain()['merge_evaluations'])
        self.checked(self.bound_turn('mismatch', version, name), version, name)
        self.assertEqual([], record_use('mismatch', body.replace('sort each group', 'omit each group')))
        self.assertEqual([], self.maintain()['merge_evaluations'])
        full = self.bound_turn('full', version, name)
        self.assertEqual(1, len(record_use('full', body)))
        self.assertEqual([], self.maintain()['merge_evaluations'])
        self.checked(full, version, name)
        return version

    def test_consolidation_keeps_complete_checked_broader_skill_and_is_reversible(self):
        version = self.covered_pair()
        self.config['skills'][self.original.name]['protect_from_archive'] = True
        blocked = self.maintain()
        self.assertEqual([], blocked['consolidations'])
        self.assertEqual([], blocked['merge_evaluations'])
        self.quality_calls.assert_not_called()
        self.assertTrue(self.original.is_dir())
        self.config['skills'][self.original.name]['protect_from_archive'] = False
        self.config['skills'][self.replacement.name]['protect_from_archive'] = True
        report = self.maintain()
        receipt, = report['consolidations']
        self.assertEqual('covered_procedure', receipt['reason'])
        self.assertEqual(self.source, receipt['source'])
        self.assertEqual(version, receipt['destination_hash'])
        _, manifest = learning_curator._manifest(self.root)
        self.assertEqual(version, manifest['archives'][receipt['archive_id']]['destination_hash'])
        self.assertEqual(version, tree_hash(self.replacement))
        self.assertFalse(self.original.exists())
        learning_curator.dispatch('restore', root=self.root, archive_id=receipt['archive_id'], state_dir=self.state)
        self.assertEqual(receipt['source_hash'], tree_hash(self.original))
        self.assertEqual([], self.maintain()['consolidations'])

    def test_similar_checked_procedure_does_not_absorb_a_unique_step(self):
        self.config.update(continuous_v1=True)
        self.config['automation'].update(auto_apply=True, improve=True)
        self.policy.update(archive_unused_after_days=1, merge_covered_skills=True)
        target = self.replacement / 'SKILL.md'
        target.write_text(target.read_text().replace('verify its output', 'list its output')
                          + '\n## More checks\n\nVerify totals for each group.\n')
        version = tree_hash(self.replacement)
        self.checked(self.bound_turn('similar', version, self.replacement.name), version, self.replacement.name)
        self.assertEqual([], self.maintain()['consolidations'])
        self.assertTrue(self.original.exists())

    def test_pin_and_manual_package_changes_prevent_automatic_archive(self):
        self.policy['archive_unused_after_days'] = 1
        learning_curator.dispatch('pin', root=self.root, skill=self.original.name, source=self.source)
        self.assertEqual(self.maintain()['automatic_archives'], [])
        learning_curator.dispatch('unpin', root=self.root, skill=self.original.name)
        path = self.original / 'SKILL.md'
        path.write_text(path.read_text(encoding='utf-8') + '\n', encoding='utf-8')
        self.assertEqual(self.maintain()['automatic_archives'], [])
        self.assertTrue(self.original.is_dir())

    def test_missing_confirmed_replacement_and_audit_mode_prevent_archival(self):
        self.policy['archive_unused_after_days'] = 1
        self.config['automation']['periodic_review']['mode'] = 'audit'
        self.assertEqual(self.maintain()['automatic_archives'], [])
        self.config['automation']['periodic_review']['mode'] = 'improve'
        self.db.execute("UPDATE task_checks SET status='diagnostic'")
        self.assertEqual(self.maintain()['automatic_archives'], [])
        self.assertTrue(self.original.is_dir())

    def test_complete_failed_train_can_select_another_replacement_before_holdout(self):
        alternate = self.skill('second-alternative')
        version = tree_hash(alternate)
        self.checked(self.bound_turn('second', version, alternate.name), version, alternate.name)
        self.policy['archive_unused_after_days'] = 1
        self.approve(self.original, self.replacement, alternate)
        self.fail_quality = lambda prompt: 'name: checked-alternative' in prompt and 'on the train' in prompt
        report = self.maintain()
        failed, accepted = report['merge_evaluations']
        self.assertEqual('train_failed', failed['status'])
        self.assertEqual({'train'}, set(failed['phases']))
        self.assertEqual('passed', accepted['status'])
        self.assertEqual(alternate.name, Path(accepted['destination']).name)
        entry, = report['automatic_archives']
        self.assertEqual(alternate.name, Path(entry['destination']).name)

    def test_failed_holdout_never_retries_with_a_different_replacement(self):
        alternate = self.skill('second-alternative')
        version = tree_hash(alternate)
        self.checked(self.bound_turn('second', version, alternate.name), version, alternate.name)
        self.policy['archive_unused_after_days'] = 1
        self.approve(self.original, self.replacement, alternate)
        self.fail_selection = lambda prompt, skill: 'holdout' in prompt and skill == self.replacement.name
        report = self.maintain()
        failed, alternate = report['merge_evaluations']
        self.assertEqual('holdout_failed', failed['status'])
        self.assertEqual('alternate_not_needed', alternate['status'])
        self.assertEqual({}, alternate['phases'])
        self.assertEqual([], report['automatic_archives'])
        self.assertTrue(self.original.exists())

    def test_native_selection_refuses_unapproved_fixture_before_model(self):
        case = {'id': 'positive', 'prompt': 'Check the fixture.', 'should_trigger': True}
        with self.assertRaisesRegex(ValueError, 'Approved fixtures changed'):
            run_eval.run_eval(self.original, [case], self.root / 'probe', 'test-model', harness='codex',
                              selection_only=True, expected_fixture_hashes={'positive': {'file.txt': 'old'}})
        self.selection_calls.assert_not_called()

    def test_cross_skill_prompt_reuse_blocks_model_calls(self):
        self.policy['archive_unused_after_days'] = 1
        same = 'Create a report for the same approved sample.'
        self.approve(self.original, self.replacement,
                     shared_prompt={(self.original.name, 'train'): same, (self.replacement.name, 'holdout'): same})
        report = self.maintain()
        self.assertIn('overlap', report['merge_evaluations'][0]['blocked_reason'])
        self.quality_calls.assert_not_called()
        self.selection_calls.assert_not_called()
        self.assertEqual([], report['automatic_archives'])

    def test_missing_close_negatives_blocks_model_calls(self):
        self.policy['archive_unused_after_days'] = 1
        self.approve(self.original, self.replacement, close_negatives=False)
        report = self.maintain()
        self.assertIn('close-negative', report['merge_evaluations'][0]['blocked_reason'])
        self.quality_calls.assert_not_called()
        self.selection_calls.assert_not_called()
        self.assertEqual([], report['automatic_archives'])

    def test_stale_approved_cases_prevent_archival_after_completed_checks(self):
        self.policy['archive_unused_after_days'] = 1
        self.approve(self.original, self.replacement)
        approved = self.config['automation']['cases'][self.original.name]['holdout']

        def mutate_after_freeze(prompt):
            if 'holdout' in prompt:
                with (self.root / approved).open('a', encoding='utf-8') as stream:
                    stream.write(' ')

        self.on_selection = mutate_after_freeze
        report = self.maintain()
        self.assertEqual('blocked', report['merge_evaluations'][0]['status'])
        self.assertIn('dataset changed', report['merge_evaluations'][0]['blocked_reason'])
        self.assertEqual([], report['automatic_archives'])
        self.assertTrue(self.original.exists())

    def test_protected_duplicate_can_still_be_selected_for_learning(self):
        self.policy['archive_unused_after_days'] = 1
        self.approve(self.original, self.replacement)
        self.config['skills'][self.original.name]['protect_from_archive'] = True
        report = self.maintain()
        self.assertEqual([], report['merge_evaluations'])
        self.assertEqual([], report['automatic_archives'])
        self.quality_calls.assert_not_called()
        source = next(item for item in report['inventory'] if item['source'] == self.source)
        self.assertTrue(source['selected_for_learning'])
        self.assertIn('protected_from_archive', source['archive_blockers'])
        self.assertTrue(self.original.is_dir())

    def test_automatic_observation_window_includes_boundary(self):
        from scripts.learning_automation import AUTOMATIC_CONTINUOUS

        self.policy['archive_unused_after_days'] = AUTOMATIC_CONTINUOUS['archive_unused_after_days']
        self.approve(self.original, self.replacement)
        cutoff = 10 + 90 * 86400
        before = learning_library.maintain(self.config, self.db, guard=lambda: None, now=cutoff - 1)
        self.assertEqual([], before['merge_evaluations'])
        self.quality_calls.assert_not_called()
        self.assertTrue(self.original.is_dir())
        at_boundary = learning_library.maintain(self.config, self.db, guard=lambda: None, now=cutoff)
        self.assertEqual(1, len(at_boundary['automatic_archives']))

    def test_individual_opt_out_blocks_exact_duplicate_archival(self):
        self.policy['archive_unused_after_days'] = 1
        self.approve(self.original, self.replacement)
        for skill in (self.original, self.replacement):
            with self.subTest(role=skill.name):
                self.config['skills'][skill.name]['auto_apply'] = False
                self.assertEqual([], self.maintain()['automatic_archives'])
                del self.config['skills'][skill.name]['auto_apply']
        self.quality_calls.assert_not_called()

    def test_incomplete_quality_does_not_switch_to_alternate_or_touch_holdout(self):
        alternate = self.skill('second-alternative')
        version = tree_hash(alternate)
        self.checked(self.bound_turn('second', version, alternate.name), version, alternate.name)
        self.policy['archive_unused_after_days'] = 1
        self.approve(self.original, self.replacement, alternate)
        self.quality_calls.side_effect = lambda *args, **kwargs: {'status': 'timeout'}
        report = self.maintain()
        blocked, alternate = report['merge_evaluations']
        self.assertIn('incomplete', blocked['blocked_reason'])
        self.assertEqual({'train'}, set(blocked['phases']))
        self.assertEqual({}, alternate['phases'])
        self.selection_calls.assert_not_called()
        self.assertTrue(self.original.exists())

    def test_native_selection_must_use_the_same_environment_for_both_arms(self):
        self.policy['archive_unused_after_days'] = 1
        self.approve(self.original, self.replacement)

        def changed_runtime(prompt, output, model, **kwargs):
            result = self.run_selection_model(prompt, output, model, **kwargs)
            if kwargs['skill'].name == self.replacement.name:
                result['environment'] = {**result['environment'], 'configuration_fingerprint': 'changed'}
            return result

        self.selection_calls.side_effect = changed_runtime
        report = self.maintain()
        self.assertIn('environment changed', report['merge_evaluations'][0]['blocked_reason'])
        self.assertTrue(self.original.exists())
