"""One first-pass problem per enrolled skill snapshot. No external model or client."""
import json
from unittest.mock import patch

from scripts import learning, learning_assessment, learning_outcomes
from scripts.learning_observations import write_observation
from scripts.utils import tree_hash
from tests.test_learning_followup import FollowupFixture


class ProblemTests(FollowupFixture):
    def setUp(self):
        super().setUp()
        self.rules.update(ab_before_apply=False, followup_comparisons=False)
        self.enable()

    def turn(self, session, *, client='codex_cli'):
        key = ('codex' if client.startswith('codex') else client, session, 'first')
        inventory = learning.source_inventory(self.config)
        learning.observe(self.project, *key, 'user', 'Sort these private labels: oak, elm.', [],
                         defer_feedback=True)
        learning.observe(self.project, *key, 'assistant', 'A private result.', inventory,
                         capture_facts={'journal': {'client': client, 'reads': inventory}})
        return key

    def verdict(self, key, kind, *, proof=None):
        version = tree_hash(self.skill)
        details = {'review_turn': 'later'}
        if proof:
            details = {'proof': {'provenance': 'native', 'case_id': 'private-case', 'skill': 'ledger',
                                 'version': version, 'input_hash': proof, 'artifacts': {'result': 'a' * 64},
                                 'tool_event_hashes': ['1' * 64]}}
        with learning.connection(self.config) as db:
            write_observation(db, *key, 'example', kind, 'private-topic', 'group',
                              bindings={'ledger': version}, excerpt='Private review.', case_id='private-case',
                              details=details)

    def history(self, *, write=False, now=100):
        with learning.connection(self.config) as db:
            if not write:
                db.execute('PRAGMA query_only=ON')
            report = learning_assessment.current_assessment(db, self.config)
            self.assertIn('problem_history', report)
            from scripts import learning_problems
            if write:
                return learning_problems.reconcile(db, self.config, now=now)
            return learning_problems.status(db, self.config, now=now)

    def one(self, state, **kwargs):
        row, = self.history(**kwargs)['problems']
        self.assertEqual(row['state'], state)
        return row

    def test_scheduled_pass_persists_first_version_failure_without_comparison(self):
        self.verdict(self.turn('private-session'), 'failure', proof='d' * 64)
        self.assertEqual(self.assess(), {})
        row = self.one('confirmed')
        self.assertTrue(row['persisted'])
        self.assertIsNone(row['previous_version'])
        self.assertIn('previous_version', row['missing'])
        self.assertTrue(row['risk'])
        fact, = row['evidence']
        self.assertEqual((fact['client'], fact['outcome']), ('codex_cli', 'failure'))
        self.assertTrue(fact['observation_ids'])
        with learning.connection(self.config) as db:
            self.assertEqual(fact['attempt_id'], db.execute('SELECT id FROM outcome_attempts').fetchone()[0])
            self.assertEqual(db.execute('SELECT count(*) FROM learning_problems').fetchone()[0], 1)
            raw = json.dumps([row, [list(r) for r in db.execute('SELECT * FROM learning_problems')]])
            for text in ('private-session', 'private-case', 'private-topic', 'Private review', 'oak, elm',
                         'A private result', 'd' * 64, str(self.project)):
                self.assertNotIn(text, raw)

    def test_read_only_projection_and_repeat_do_not_advance_the_problem(self):
        self.verdict(self.turn('first'), 'failure', proof='f' * 64)
        preview = self.one('confirmed')
        self.assertFalse(preview['persisted'])
        with learning.connection(self.config) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_problems'").fetchone())
        initial = self.one('confirmed', write=True)
        self.verdict(self.turn('second'), 'failure', proof='f' * 64)
        again = self.one('confirmed', write=True, now=142)
        self.assertEqual(again['age_seconds'], 42)
        self.assertEqual(again['problem_id'], initial['problem_id'])
        self.assertEqual(again['evidence_hash'], initial['evidence_hash'])
        self.assertEqual(again['revision'], 1)
        self.assertEqual(len({r['unit_id'] for r in again['evidence']}), 1)
        self.assertEqual(self.one('confirmed', now=142), again)

    def test_late_feedback_strengthens_then_withdraws_one_reason(self):
        self.verdict(self.turn('old'), 'success')
        record = self.publish()
        key = self.turn('one')
        self.verdict(key, 'correction')
        weak = self.one('monitoring', write=True)
        self.assertFalse(weak['risk'])
        self.assertEqual(weak['previous_version'], record['source_hash'])
        self.assertIn('independent_confirmation', weak['missing'])
        self.verdict(self.turn('two'), 'failure')
        strong = self.one('confirmed', write=True, now=105)
        self.assertTrue(strong['risk'])
        self.assertEqual({e['role'] for e in strong['evidence']}, {'previous', 'current'})
        self.assertNotEqual(weak['evidence_hash'], strong['evidence_hash'])
        with learning.connection(self.config) as db:
            db.execute("DELETE FROM observations WHERE session='old'")
        self.assertFalse(self.one('monitoring')['persisted'])
        self.one('monitoring', write=True, now=110)
        with learning.connection(self.config) as db:
            db.execute('DELETE FROM observations')
        gone = self.one('withdrawn', write=True, now=116)
        self.assertEqual(gone['evidence'], [])
        self.assertEqual(gone['problem_id'], weak['problem_id'])
        self.assertEqual((gone['age_seconds'], gone['revision']), (16, 4))
        self.assertEqual(self.one('withdrawn', write=True, now=120)['revision'], 4)

    def test_profiles_and_clients_share_no_confirmation(self):
        self.verdict(self.turn('old'), 'success')
        self.publish()
        for client in ('codex_cli', 'codex_desktop', 'opencode'):
            self.verdict(self.turn(client, client=client), 'correction')
        row = self.one('monitoring', write=True)
        self.assertFalse(row['risk'])
        self.assertEqual({e['client'] for e in row['evidence']}, {'codex_cli', 'codex_desktop', 'opencode'})
        with learning.connection(self.config) as db:
            ordinary = learning_outcomes.publication_outcomes(db, self.config)
            result = ordinary('ledger', row['version'], row['previous_version'])
            self.assertEqual(result['risk'], row['risk'])
            self.assertNotIn('evidence', result)

    def test_unknown_disabled_and_excluded_inputs_cannot_create_or_reveal_a_problem(self):
        key = self.turn('unknown')
        self.assertEqual(self.history(write=True)['problems'], [])
        self.verdict(key, 'failure', proof='c' * 64)
        stored = self.one('confirmed', write=True)
        with patch.dict(self.config, continuous_disabled=True):
            from scripts import learning_problems
            with learning.connection(self.config) as db:
                self.assertEqual(learning_problems.reconcile(db, self.config)['status'], 'disabled')
        with patch.dict(self.config, excluded_skills=['ledger']):
            self.assertEqual(self.history(write=True)['problems'], [])
        self.assertEqual(self.one('confirmed'), stored)

    def test_withdrawal_during_first_sync_leaves_the_journal_unchanged(self):
        from scripts.learning_scheduler_registry import InspectionStopped, WorkerInspection

        self.verdict(self.turn('direct'), 'failure', proof='d' * 64)
        self.assertFalse(self.one('confirmed')['persisted'])
        from scripts import learning_problems

        revoked = []

        def observe(query):
            if 'INSERT INTO learning_problem_events' in query:
                revoked.append(True)

        with learning.connection(self.config) as db:
            db.set_trace_callback(observe)
            reader = WorkerInspection(db, lambda: not revoked)
            with self.assertRaises(InspectionStopped):
                learning_problems.reconcile(db, self.config, reader=reader)
            self.assertTrue(revoked)
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master "
                                        "WHERE name LIKE 'learning_problem%'").fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM observations').fetchone()[0], 1)
        self.assertEqual(self.one('confirmed', write=True)['revision'], 1)

    def test_concurrent_retraction_defers_instead_of_recording_stale_facts(self):
        from contextlib import closing
        import sqlite3

        self.verdict(self.turn('direct'), 'failure', proof='a' * 64)
        self.assertFalse(self.one('confirmed')['persisted'])
        from scripts import learning_problems

        project = learning_problems._projection

        def retract(*args):
            result = project(*args)
            with closing(sqlite3.connect(self.state / 'journal.sqlite')) as writer, writer:
                writer.execute('DELETE FROM observations')
            return result

        with learning.connection(self.config) as db, patch.object(learning_problems, '_projection', retract):
            report = learning_problems.reconcile(db, self.config)
            self.assertEqual(report, {'status': 'deferred', 'problems': []})
            self.assertFalse(db.in_transaction)
        self.assertEqual(self.history(write=True)['problems'], [])

    def test_authorized_periodic_review_records_without_changing_the_cohort(self):
        from scripts import learning_periodic

        self.rules.update(periodic_review={'enabled': True, 'mode': 'audit'})
        self.enable()
        self.verdict(self.turn('periodic'), 'failure', proof='c' * 64)
        with learning.connection(self.config) as db:
            learning_periodic.run_review(self.config, db, 1)
        row = self.one('confirmed')
        self.assertTrue(row['persisted'])
        self.assertEqual(row['revision'], 1)
        with learning.connection(self.config) as db:
            learning_periodic.run_review(self.config, db, 1)
            self.assertEqual(db.execute('SELECT count(*) FROM learning_problem_events').fetchone()[0], 1)
        self.assertEqual(self.one('confirmed'), row)

    def test_nested_write_preserves_the_callers_transaction(self):
        self.verdict(self.turn('nested'), 'failure', proof='c' * 64)
        self.assertFalse(self.one('confirmed')['persisted'])
        from scripts import learning_problems

        with learning.connection(self.config) as db:
            db.execute('BEGIN IMMEDIATE')
            learning_problems.reconcile(db, self.config)
            self.assertTrue(db.in_transaction)
            self.assertEqual(db.execute('SELECT count(*) FROM learning_problems').fetchone()[0], 1)
            db.rollback()
        self.assertFalse(self.one('confirmed')['persisted'])

    def test_new_verdict_changes_the_basis_of_the_same_attempt(self):
        key = self.turn('one')
        self.verdict(key, 'failure', proof='d' * 64)
        original = self.one('confirmed', write=True)
        self.verdict(key, 'correction')
        updated = self.one('confirmed', write=True)
        self.assertEqual(original['problem_id'], updated['problem_id'])
        self.assertNotEqual(original['evidence_hash'], updated['evidence_hash'])
        self.assertEqual(updated['revision'], 2)
        self.assertEqual(updated['evidence'][0]['verdicts'], ['correction', 'failure'])

    def test_legacy_verified_revision_is_observed_without_materializing_snapshots(self):
        from scripts import learning_promotion
        from scripts.utils import write_json

        self.verdict(self.turn('previous'), 'success')
        old = tree_hash(self.skill)
        candidate = self.home / 'replacement'
        candidate.mkdir()
        (candidate / 'SKILL.md').write_text(self.manifest.read_text() + 'Add labels.\n')
        promotion = learning_promotion.promote(
            self.skill, candidate, old, self.state, expected_candidate_hash=tree_hash(candidate),
            expected_source_modes=learning_promotion.tree_modes(self.skill),
            expected_candidate_modes=learning_promotion.tree_modes(candidate))
        write_json(self.state / 'revisions' / '7' / 'ledger' / 'report.json',
                   {'skill': 'ledger', 'status': 'applied', 'scheduled': True, 'promotion': promotion,
                    'catalogs': {'codex': {'verified': True, 'target_hash': tree_hash(self.skill)}}})
        for session in ('first', 'second'):
            self.verdict(self.turn(session), 'correction')
        row = self.one('confirmed')
        self.assertEqual(row['previous_version'], old)
        self.assertFalse((self.state / 'publications').exists())

    def test_return_without_fresh_evidence_uses_the_current_predecessor(self):
        a = self.publish()['source_hash']
        b = tree_hash(self.skill)
        self.verdict(self.turn('early-b'), 'failure', proof='d' * 64)
        first = self.one('confirmed', write=True)
        self.assertEqual(first['previous_version'], a)
        c = '3' * 64
        from scripts.learning_journal import _digest
        candidates = [dict(kind='revision', name='ledger', source_id=_digest(str(self.skill)),
                           status='applied_checked', source_hash=before, candidate_hash=after,
                           publication_ms=[stamp, stamp + 1])
                      for before, after, stamp in ((a, b, 10), (b, c, 20), (c, b, 30))]
        with patch.object(learning, 'staged_candidates', return_value=candidates):
            row = self.one('withdrawn', write=True)
            self.assertEqual(row['problem_id'], first['problem_id'])
            self.assertEqual(row['previous_version'], c)
            self.assertEqual(row['evidence'], [])
            self.assertEqual(self.one('withdrawn'), row)

    def test_superseded_keeps_transitions_without_retaining_erased_facts(self):
        self.verdict(self.turn('direct'), 'failure', proof='b' * 64)
        first = self.one('confirmed', write=True)
        self.manifest.write_text(self.manifest.read_text() + 'Owner change.\n')
        self.one('superseded', write=True)
        with learning.connection(self.config) as db:
            db.execute('DELETE FROM observations')
            db.execute('DELETE FROM messages')
            db.commit()
        self.assertEqual(self.one('superseded')['evidence'], [])
        self.one('superseded', write=True)
        with learning.connection(self.config) as db:
            stored = json.loads(db.execute('SELECT record FROM learning_problems').fetchone()[0])
            self.assertEqual(stored['evidence'], [])
            self.assertNotIn(first['evidence'][0]['attempt_id'], json.dumps(stored))
            self.assertEqual([r[0] for r in db.execute(
                'SELECT state FROM learning_problem_events ORDER BY revision')], ['confirmed', 'superseded'])

    def test_owner_edit_during_sync_defers_the_former_version(self):
        self.verdict(self.turn('direct'), 'failure', proof='c' * 64)
        self.assertFalse(self.one('confirmed')['persisted'])
        from scripts import learning_problems

        project = learning_problems._projection

        def edit(*args):
            result = project(*args)
            self.manifest.write_text(self.manifest.read_text() + 'Changed during sync.\n')
            return result

        with learning.connection(self.config) as db, patch.object(learning_problems, '_projection', edit):
            report = learning_problems.reconcile(db, self.config)
            self.assertEqual(report, {'status': 'deferred', 'problems': []})
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sqlite_master "
                                        "WHERE name='learning_problems'").fetchone()[0], 0)
        self.assertEqual(self.history(write=True)['problems'], [])


    def test_manual_edit_supersedes_a_reason_without_claiming_repair(self):
        self.verdict(self.turn('current'), 'failure', proof='a' * 64)
        initial = self.one('confirmed', write=True)
        self.manifest.write_text(self.manifest.read_text() + 'Owner update.\n')
        old = self.one('superseded', write=True)
        self.assertEqual(old['problem_id'], initial['problem_id'])
        self.assertNotEqual(tree_hash(self.skill), old['version'])
        self.assertFalse(old['risk'])
        self.assertIn('verified_repair', old['missing'])
        self.assertEqual(self.one('superseded', write=True)['revision'], 2)
