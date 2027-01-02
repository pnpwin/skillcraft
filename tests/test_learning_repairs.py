"""An existing Improve queue item owns each supported first-pass repair."""
import json
from unittest.mock import patch

from scripts import learning, learning_after_turn, learning_batch, learning_curator
from scripts import learning_periodic, learning_problems, learning_reflection
from scripts.learning_observations import write_observation
from scripts.utils import tree_hash, write_json
from tests.test_learning_followup import FollowupFixture


class RepairTests(FollowupFixture):
    def setUp(self):
        super().setUp()
        self.rules.update(ab_before_apply=False, followup_comparisons=False,
                          periodic_review={'enabled': True, 'mode': 'improve'},
                          after_turn={'enabled': False})
        self.enable()
        self.db = self.enterContext(learning.connection(self.config))
        learning_after_turn.ensure_schema(self.db)
        learning_batch.due(self.db, self.rules)
        self.db.execute("UPDATE learning_automation_schedule SET next_due_at='2099-12-01T00:00:00Z'")
        self.db.commit()

    def fact(self, session, kind='correction', *, teach=True):
        key = ('codex', session, 'first')
        inventory = learning.source_inventory(self.config)
        prompt = 'List each invoice in the selected report.'
        learning.observe(self.project, *key, 'user', prompt, [], defer_feedback=True)
        learning.observe(self.project, *key, 'assistant', 'A total.', inventory,
                         capture_facts={'journal': {'client': 'codex_cli', 'reads': inventory}})
        version = tree_hash(self.skill)
        details = {'review_turn': 'later'}
        if teach and kind == 'correction':
            details.update(prompt=prompt, answer='A total.', check={'type': 'contains', 'value': 'invoice'})
        if kind == 'failure':
            details.update(proof={'provenance': 'native', 'case_id': 'case', 'skill': 'ledger',
                                  'version': version, 'input_hash': 'e' * 64, 'artifacts': {'result': 'a' * 64},
                                  'tool_event_hashes': ['1' * 64]})
        write_observation(self.db, *key, 'example', kind, 'invoice', session, bindings={'ledger': version},
                          excerpt=f'Always include every invoice from group {session}.', details=details,
                          case_id='case' if kind == 'failure' else None)
        self.db.commit()
        return self.db.execute("SELECT * FROM observations WHERE session=? AND kind=?", (session, kind)).fetchone()

    def repeated(self):
        self.fact('prior', 'success')
        self.publish()
        rows = [self.fact('first'), self.fact('second')]
        self.assertEqual(self.problem()['state'], 'confirmed')
        return rows

    def problem(self):
        row, = learning_problems.status(self.db, self.config)['problems']
        return row

    def review(self, review_id=1):
        report = learning_periodic.run_review(self.config, self.db, review_id)
        self.assertTrue(all(i.get('ab_calls') == 0 for i in report['items']), report)
        return report

    def pending(self):
        return self.db.execute("SELECT * FROM after_turn_queue WHERE status='pending' ORDER BY id").fetchall()

    def run_item(self, job):
        return learning_batch.run_batch(self.config, self.db, after_turn_id=job['id'], update=self.fail)

    def other_feedback(self, session='calendar'):
        write_observation(self.db, 'codex', session, 'first', 'label', 'correction', session, session,
                          excerpt='Sort the reports by date.', bindings={'ledger': tree_hash(self.skill)},
                          details={'prompt': 'Order the reports.', 'answer': 'By name.', 'review_turn': 'fix',
                                   'check': {'type': 'contains', 'value': 'date'}})
        return self.db.execute('SELECT * FROM observations WHERE session=?', (session,)).fetchone()

    def test_deferred_repair_does_not_hide_an_ordinary_delivery(self):
        from pathlib import Path
        from scripts import learning_periodic_schedule as schedule

        self.fact('checked', 'failure')
        ordinary = self.other_feedback()
        review_id = schedule.prepare(self.db, self.config, force=True)['id']
        schedule.mark_running(self.db, review_id)
        report = self.review(review_id)
        schedule.mark_handled(self.db, review_id, self.config, report)
        job, = self.pending()
        self.assertEqual(json.loads(job['row_ids']), [ordinary['id']])
        item, = report['items']
        queue = item['reflect_queue']
        self.assertEqual(queue['reason'], 'needs_instruction_or_verified_repair')
        self.assertEqual((queue['enqueued'], queue['duplicates']), (1, 0))
        self.assertEqual((queue['status'], queue['repair_status']), ('enqueued', 'deferred'))
        html = Path(report['report_html']).read_text()
        self.assertIn('(1 enqueued, 0 duplicates)', html)
        self.assertIn('Repair deferred · needs_instruction_or_verified_repair', html)
        public = schedule.status(self.db, self.config)['last_review']['reflect_queue']
        self.assertEqual((public['enqueued'], public['duplicates']), (1, 0))
        self.assertFalse(self.review(review_id + 1)['items'])

    def test_grouped_feedback_is_one_delivery_without_a_false_duplicate(self):
        self.repeated()
        item, = self.review()['items']
        queue = item['reflect_queue']
        job, = self.pending()
        self.assertEqual(queue['queue_id'], job['id'])
        self.assertEqual((queue['eligible'], queue['enqueued'], queue['duplicates']), (2, 1, 0))

    def test_ordinary_and_grouped_feedback_count_distinct_jobs(self):
        self.repeated()
        self.other_feedback()
        item, = self.review()['items']
        self.assertEqual(len(self.pending()), 2)
        queue = item['reflect_queue']
        self.assertEqual((queue['enqueued'], queue['duplicates']), (2, 0))
        self.other_feedback('second-calendar')
        item, = self.review(2)['items']
        self.assertEqual(len(self.pending()), 3)
        later = item['reflect_queue']
        self.assertEqual((later['enqueued'], later['duplicates']), (1, 2))

    def test_adopting_two_prequeued_corrections_counts_one_existing_job(self):
        rows = self.repeated()
        jobs = learning_after_turn.enqueue_observations(self.db, rows)
        item, = self.review()['items']
        job, = self.pending()
        self.assertEqual(job['id'], jobs[0]['id'])
        queue = item['reflect_queue']
        self.assertEqual((queue['enqueued'], queue['duplicates']), (0, 1))

    def test_resumed_repair_outside_the_latest_feedback_counts_as_new_work(self):
        rows = self.repeated()
        self.review()
        job, = self.pending()
        self.db.execute("UPDATE observations SET kind='success' WHERE id=?", (rows[1]['id'],))
        self.db.commit()
        learning_problems.reconcile(self.db, self.config)
        self.assertFalse(self.pending())
        self.db.execute("UPDATE observations SET kind='correction' WHERE id=?", (rows[1]['id'],))
        for index in range(24):
            self.other_feedback(f'calendar-{index}')
        self.db.commit()
        item, = self.review(2)['items']
        queue = item['reflect_queue']
        self.assertEqual(queue['queue_id'], job['id'])
        self.assertEqual(len(self.pending()), 25)
        self.assertEqual((queue['enqueued'], queue['duplicates']), (25, 0))

    def test_refreshed_binding_keeps_a_job_that_was_pending_before_reconciliation(self):
        self.repeated()
        self.review()
        job, = self.pending()
        self.fact('third', teach=False)
        self.other_feedback()
        self.db.commit()
        item, = self.review(2)['items']
        queue = item['reflect_queue']
        self.assertEqual(queue['queue_id'], job['id'])
        self.assertEqual(len(self.pending()), 2)
        self.assertEqual((queue['enqueued'], queue['duplicates']), (1, 1))

    def test_resuming_the_same_review_keeps_the_original_queue_counts(self):
        self.repeated()
        self.review()
        job, = self.pending()
        self.fact('third', teach=False)
        self.other_feedback()
        self.db.commit()
        with patch.object(learning_periodic, '_review_evidence', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.review(2)
        self.db.rollback()
        self.assertFalse(self.pending())
        item, = self.review(2)['items']
        queue = item['reflect_queue']
        self.assertEqual(queue['queue_id'], job['id'])
        self.assertEqual(len(self.pending()), 2)
        self.assertEqual((queue['enqueued'], queue['duplicates']), (1, 1))

    def test_one_queue_item_owns_two_distinct_corrections_and_replay(self):
        rows = self.repeated()
        entry, = self.review()['items']
        self.assertEqual(len(self.pending()), 1)
        job, = self.pending()
        self.assertEqual(json.loads(job['row_ids']), [r['id'] for r in rows])
        self.assertEqual(entry['reflect_queue']['enqueued'], 1)
        problem = self.problem()
        self.assertEqual(entry['problem']['problem_id'], problem['problem_id'])
        self.assertEqual(entry['problem']['evidence_hash'], problem['evidence_hash'])
        self.assertEqual(problem['improve']['queue_id'], job['id'])
        self.review(2)
        self.assertEqual([row['id'] for row in self.pending()], [job['id']])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM after_turn_attempts").fetchone()[0], 0)

    def test_adopt_early_delivery_without_reordering_unrelated_work(self):
        rows = self.repeated()
        jobs = learning_after_turn.enqueue_observations(self.db, rows)
        self.assertEqual(len(jobs), 2)
        self.db.execute("""INSERT INTO after_turn_queue
            (witness,topic,row_ids,source_harness,source_session,source_turn,status,created_at,updated_at)
            VALUES('other','unrelated','[]','codex','other','t','pending','1','1')""")
        self.db.commit()
        self.review()
        self.assertEqual([r['witness'] for r in self.pending()], [jobs[0]['witness'], 'other'])
        self.assertFalse(any(i['operation'] == 'reflect' for i in learning_reflection.plan(
            self.db, self.config, [])))
        self.assertEqual(self.problem()['improve']['queue_id'], jobs[0]['id'])

    def test_first_failure_has_a_reason_but_no_fabricated_lesson(self):
        self.fact('first', 'failure')
        item, = self.review()['items']
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.problem()['state'], 'confirmed')
        self.assertEqual(item['reflect_queue'].get('reason'), 'needs_instruction_or_verified_repair')
        self.assertEqual(self.problem()['improve']['reason'], item['reflect_queue']['reason'])

    def test_stale_plan_cannot_spend_after_withdrawal(self):
        rows = self.repeated()
        learning_periodic._ensure_review_state(self.db)
        plan, = learning_periodic._plans(self.config, self.db, self.config['automation']['periodic_review'])
        self.db.execute("DELETE FROM observations WHERE id=?", (rows[1]['id'],))
        self.db.commit()
        entry = {}
        learning_periodic._review_evidence(self.config, self.db, plan, entry, None)
        self.assertEqual(self.pending(), [])
        self.assertEqual(entry['reflect_queue']['reason'], 'problem_changed')

    def test_retraction_cancels_pending_job_without_a_model_or_new_queue(self):
        rows = self.repeated()
        self.review()
        job = self.pending()[0]
        self.db.execute("DELETE FROM observations WHERE id=?", (rows[1]['id'],))
        self.db.commit()
        learning_problems.reconcile(self.db, self.config)
        self.assertEqual(self.problem()['state'], 'monitoring')
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.run_item(job)['status'], 'no_evidence')
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM observations WHERE kind='correction'").fetchone()[0], 1)

    def respond(self, calls, *, before_reply=None, draft=True, script_changes=None):
        def model(prompt, attempt, _model, **options):
            data = json.JSONDecoder().raw_decode(prompt.split('\n', 1)[1])[0]
            calls.append(data)
            if before_reply:
                before_reply()
            proposal = {
                'decision': 'draft' if draft else 'skip', 'matches': ['ledger'], 'name': '', 'skill_md': '',
                'rule': 'Always include every invoice.', 'applies_when': 'When preparing invoice totals.',
                'source_ids': [r['id'] for r in data['turns']], 'reason': 'Missing invoices in the report.',
                'old_text': 'Report the total.', 'new_text': 'Report the total. Include every invoice.'}
            if script_changes:
                proposal.update(old_text='', new_text='', script_changes=script_changes)
                for key in ('script_templates', 'reference_changes'):
                    if key in options['output_schema']['required']:
                        proposal[key] = []
            write_json(attempt / 'response.txt', proposal)
            return {'status': 'completed'}
        return patch('scripts.runtime.run_model', side_effect=model)

    def test_one_admission_and_no_second_scheduled_claim_for_a_bound_lesson(self):
        rows = self.repeated()
        learning_after_turn.enqueue_observations(self.db, rows)
        self.db.commit()
        calls = []
        before = tree_hash(self.skill)
        with self.respond(calls):
            report = self.run_item(self.pending()[0])
            self.assertEqual(len(calls), 1, report)
            self.assertEqual(len(calls[0]['turns']), 2)
            problem = self.problem()
            self.assertEqual(calls[0]['repair'], {'defect': 'first_pass', 'name': 'ledger', 'version': before})
            self.assertEqual(self.pending(), [])
            lesson, = self.db.execute('SELECT lesson,candidate_id FROM learning_lessons').fetchall()
            self.assertIsNotNone(lesson['candidate_id'], report)
            bound = json.loads(lesson['lesson'])['problem']
            self.assertEqual(bound['problem_id'], problem['problem_id'])
            self.assertEqual(bound['version'], before)
            self.review()
            self.review(2)
            self.assertEqual(self.pending(), [])
            self.assertEqual(learning_reflection.plan(self.db, self.config, []), [])
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM after_turn_attempts").fetchone()[0], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(tree_hash(self.skill), before)

    def test_pending_job_revalidates_inputs_at_launch(self):
        rows = self.repeated()
        self.review()
        self.db.execute("UPDATE observations SET excerpt='Different feedback' WHERE id=?", (rows[1]['id'],))
        self.db.commit()
        with patch('scripts.runtime.run_model', side_effect=AssertionError('stale')) as model:
            report = self.run_item(self.pending()[0])
            model.assert_not_called()
        self.assertIn('changed', json.dumps(report))
        self.assertFalse(self.db.execute('SELECT 1 FROM after_turn_attempts').fetchone())

    def test_lost_confirmation_while_waiting_does_not_spend(self):
        rows = self.repeated()
        self.review()
        job = self.pending()[0]
        self.db.execute('DELETE FROM observations WHERE id=?', (rows[1]['id'],))
        self.db.commit()
        with patch('scripts.runtime.run_model', side_effect=AssertionError('stale')) as model:
            self.run_item(job)
            model.assert_not_called()
        self.assertEqual(self.pending(), [])
        self.assertFalse(self.db.execute('SELECT 1 FROM after_turn_attempts').fetchone())

    def test_repair_stops_when_the_owner_changes_the_tree_or_pins_it(self):
        self.repeated()
        self.review()
        learning_curator.pin(root=self.project, skill='ledger', source='.agents/skills/ledger')
        before = tree_hash(self.skill)
        with patch('scripts.runtime.run_model', side_effect=AssertionError('pinned')) as model:
            self.run_item(self.pending()[0])
            model.assert_not_called()
        self.assertEqual(tree_hash(self.skill), before)

    def test_revocation_after_decision_retains_a_reason_without_publication(self):
        rows = self.repeated()
        self.review()
        before = tree_hash(self.skill)
        calls = []

        def retract():
            self.db.execute("DELETE FROM observations WHERE id=?", (rows[1]['id'],))
            self.db.commit()

        with self.respond(calls, before_reply=retract):
            result = self.run_item(self.pending()[0])
        self.assertEqual(len(calls), 1)
        self.assertIn('changed', json.dumps(result))
        self.assertEqual([r['id'] for r in learning.staged_candidates(self.state, limit=None)], ['fixture'])
        self.assertEqual(tree_hash(self.skill), before)

    def publication(self, *, retract=False, instruction='Always also include every invoice in the selected report.',
                    during_catalog=None, expect_rollback=False, interrupt=False, missing_instruction=False):
        from scripts.learning_basic import review
        from tests.test_learning_basic import BasicPublicationTests

        self.rules.update(auto_apply=True)
        self.enable()
        self.fact('prior', 'success')
        self.publish()
        self.fact('owner')
        self.fact('support', teach=False)
        self.db.execute("UPDATE observations SET excerpt=? WHERE session='owner'", (instruction,))
        self.db.commit()
        self.review()
        before = self.manifest.read_text()
        job, = self.pending()
        self.assertIn('improve', self.problem())
        self.assertEqual(self.problem()['improve']['queue_id'], job['id'])
        calls = []

        def verify(config, db, rows, lesson, record, candidate):
            proof = review(config, db, rows, lesson, record, candidate)
            self.assertEqual(proof['candidate_hash'], tree_hash(candidate))
            self.assertEqual(proof['binding'], 'verbatim_owner_instruction_v2')
            if retract:
                db.execute("DELETE FROM observations WHERE session='support'")
            return proof

        def probe(target, *, harness):
            nonlocal interrupt
            if during_catalog:
                self.assertNotEqual(self.manifest.read_text(), before)
                during_catalog()
            if interrupt:
                interrupt = False
                raise KeyboardInterrupt
            return BasicPublicationTests.native_probe(target, harness=harness)

        with (self.respond(calls),
              patch('scripts.learning_candidates.verify_candidate', side_effect=AssertionError('A/B not approved')),
              patch('scripts.learning_basic.review', side_effect=verify) as checked,
              patch('scripts.learning_worker.run_model', side_effect=AssertionError('unexpected model call')),
              patch('scripts.learning_candidates.native_catalog_probe', return_value=probe) as catalog):
            if interrupt:
                with self.assertRaises(KeyboardInterrupt):
                    self.run_item(job)
                self.assertNotEqual(self.manifest.read_text(), before)
                during_catalog = None
                checked.assert_called_once()
                checked.reset_mock()
                catalog.reset_mock()
            report = self.run_item(job)
        self.assertEqual(len(calls), 1, report)
        if missing_instruction:
            checked.assert_not_called()
            catalog.assert_not_called()
            self.assertEqual(self.manifest.read_text(), before)
            self.assertEqual(report['items'][0]['result']['recovery'], 'rolled_back')
            return
        self.assertEqual(checked.call_count, 1, report)
        if retract:
            self.assertEqual(self.manifest.read_text(), before)
            catalog.assert_not_called()
            self.assertIn('changed', json.dumps(report))
            return
        self.assertEqual(catalog.call_count, 1, report)
        result = report['items'][0]['result']['candidate']
        if expect_rollback:
            self.assertEqual(self.manifest.read_text(), before)
            self.assertEqual(result['status'], 'needs_review', result)
            revision, = [r for r in learning.staged_candidates(self.state, limit=None) if r['id'] != 'fixture']
            self.assertEqual(revision['status'], 'rolled_back')
            self.assertFalse(revision['catalog']['verified'])
            return
        self.assertEqual(result['status'], 'applied_checked', result)
        self.assertEqual(result['ab'], 'skipped')
        self.assertIn(instruction, self.manifest.read_text())
        self.assertIn('Report the total.', self.manifest.read_text())
        self.assertEqual(result['candidate']['candidate_hash'], tree_hash(self.skill))
        self.assertEqual(result['candidate']['lesson']['problem']['queue_id'], job['id'])

    def after_publication(self, session, *, client='codex_cli', note=None, **changes):
        row = self.fact(session)
        original = self.db.execute("SELECT excerpt,details FROM observations WHERE session='owner'").fetchone()
        details = dict(json.loads(original['details']), **changes)
        # A new queue topic avoids the early deduplication of identical delivery witnesses.
        self.db.execute("UPDATE observations SET topic='ledger',excerpt=?,details=? WHERE id=?",
                        (note or original['excerpt'], json.dumps(details), row['id']))
        current = learning.staged_candidates(self.state, limit=None, publication_times=True)[0]
        stamp = current['publication_ms'][1] + 10
        self.db.execute("""UPDATE outcome_attempts SET started_at_ms=?,finished_at_ms=?,client=?
            WHERE answer_seq IN (SELECT seq FROM messages WHERE session=?)""", (stamp, stamp, client, session))
        self.db.commit()
        return self.db.execute("SELECT * FROM observations WHERE id=?", (row['id'],)).fetchone()

    def withheld_feedback(self):
        problems = learning_problems.status(self.db, self.config)['problems']
        repair, = [p['repair'] for p in problems if p.get('repair')]
        self.assertEqual((repair['status'], repair['evidence']), ('awaiting_use', []))
        return repair['withheld_observation_ids']

    def test_unchecked_training_feedback_spends_no_new_early_slot(self):
        self.publication()
        row = self.after_publication('copy')
        job, = learning_after_turn.enqueue_observations(self.db, [row])
        self.db.commit()
        calls = []
        with self.respond(calls, draft=False):
            self.run_item(job)
        self.assertEqual(calls, [])
        self.assertEqual(learning_after_turn.status(self.db)['attempts_24h'], 1)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.withheld_feedback(), [row['id']])

    def test_periodic_feedback_omits_all_unchecked_training_copies(self):
        self.publication()
        rows = [self.after_publication(s) for s in ('copy', 'another')]
        item, = self.review(2)['items']
        self.assertEqual(item['reflect_queue']['eligible'], 0)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.withheld_feedback(), [r['id'] for r in rows])

    def test_scheduled_feedback_keeps_the_new_answer_with_the_same_instruction(self):
        self.publication()
        self.after_publication('copy')
        fresh = self.after_publication('fresh', answer='Different totals.')
        self.db.execute("UPDATE learning_automation_schedule SET last_started_at='2000-01-01T00:00:00Z'")
        self.db.commit()
        calls = []
        with self.respond(calls, draft=False):
            learning_batch.run_batch(self.config, self.db, update=self.fail)
        self.assertEqual([[r['id'] for r in c['turns']] for c in calls], [[fresh['id']]])

    def test_multiple_reads_of_the_training_source_are_one_correction(self):
        from scripts import learning_journal

        real_reads = learning_journal.reads

        def repeated_reads(facts):
            return [dict(row, id=f'read-{n}') for row in real_reads(facts) for n in (1, 2)]

        with patch.object(learning_journal, 'reads', side_effect=repeated_reads):
            self.publication()
        count, = self.db.execute("""SELECT COUNT(*) FROM outcome_reads r JOIN outcome_attempts a ON r.attempt=a.id
            JOIN messages m ON m.seq=a.answer_seq WHERE m.session='owner'""").fetchone()
        self.assertEqual(count, 2)
        row = self.after_publication('copy')
        self.assertEqual(self.withheld_feedback(), [row['id']])

    def test_identical_correction_from_another_profile_stays_available(self):
        self.publication()
        self.after_publication('other-profile')
        self.db.execute("""UPDATE outcome_tasks SET profile_id=? WHERE id IN (
            SELECT a.task FROM outcome_attempts a JOIN messages m ON a.answer_seq=m.seq
            WHERE m.session='other-profile')""", ('b' * 64,))
        self.db.commit()
        self.assertEqual(self.withheld_feedback(), [])

    def test_same_prompt_does_not_hide_unrelated_feedback(self):
        self.publication()
        self.after_publication('other-client', client='codex_desktop')
        self.after_publication('another-note', note='Always also include the invoice dates.')
        self.after_publication('check', check={'type': 'contains', 'value': 'date'})
        self.after_publication('tools', recovered_tools=['read'])
        self.after_publication('case', prompt='List EACH invoice in the selected report.')
        self.assertEqual(self.withheld_feedback(), [])

    def test_rewritten_feedback_cannot_supply_a_new_training_identity(self):
        self.publication()
        self.db.execute("UPDATE observations SET excerpt='Always include invoice dates.' WHERE session='owner'")
        self.db.commit()
        self.after_publication('later')
        self.assertEqual(self.withheld_feedback(), [])

    def test_recheck_blocks_a_training_copy_identified_after_selection(self):
        from scripts import learning_repairs

        self.publication()
        row = self.after_publication('late', client='codex_desktop')
        learning_repairs.require(self.db, self.config, None, rows=[row])
        self.db.execute("""UPDATE outcome_attempts SET client='codex_cli'
            WHERE answer_seq IN (SELECT seq FROM messages WHERE session='late')""")
        self.db.commit()
        with self.assertRaisesRegex(ValueError, 'repeat an earlier repair input'):
            learning_repairs.require(self.db, self.config, None, rows=[row])

    def test_authorized_owner_instruction_keeps_exact_review_and_catalog_check(self):
        self.publication()

    def test_retraction_during_exact_review_stops_the_write(self):
        self.publication(retract=True)

    def test_retracted_support_during_catalog_restores_original(self):
        def retract():
            with learning.connection(self.config) as writer:
                self.assertEqual(writer.execute("DELETE FROM observations WHERE session='support'").rowcount, 1)
                writer.commit()

        self.publication(during_catalog=retract, expect_rollback=True)

    def test_changed_instruction_during_catalog_restores_original(self):
        def change():
            with learning.connection(self.config) as writer:
                writer.execute("UPDATE observations SET excerpt='Other feedback' WHERE session='owner'")
                writer.commit()

        self.publication(during_catalog=change, expect_rollback=True)

    def test_pin_after_repair_exchange_still_allows_confirmation(self):
        def pin():
            learning_curator.pin(root=self.project, skill='ledger', source='.agents/skills/ledger')

        self.publication(during_catalog=pin)
        self.assertTrue(learning_curator.pinned_source(self.project, self.skill))

    def test_interrupted_repair_reuses_the_original_decision(self):
        self.publication(interrupt=True)

    def test_related_feedback_during_catalog_restores_original(self):
        self.publication(during_catalog=lambda: self.fact('later-feedback'), expect_rollback=True)

    def test_related_feedback_before_resuming_catalog_restores_original(self):
        self.publication(during_catalog=lambda: self.fact('later-feedback'), interrupt=True, expect_rollback=True)

    def test_related_feedback_before_resuming_static_repair_restores_original(self):
        from tests.revision_review_fixtures import approved_review_response

        self.rules.update(auto_apply=True)
        self.policy['skills'] = {'ledger': {'source': '.agents/skills/ledger', 'editable': ['scripts/*.py', 'SKILL.md'],
                                           'harnesses': {'codex': {'model': 'test-model'}}}}
        script = self.skill / 'scripts' / 'fixture.py'
        script.parent.mkdir()
        script.write_text('VALUE = "old"\n')
        self.enable()
        self.repeated()
        self.review()
        job, = self.pending()
        before = tree_hash(self.skill)
        calls = []

        def review(prompt, output, *args, **kwargs):
            self.assertTrue(kwargs['text_only'])
            return approved_review_response(prompt, output)

        def interrupt(target, *, harness):
            raise KeyboardInterrupt

        changes = [{'path': 'scripts/fixture.py', 'content': 'VALUE = "new"\n'}]
        with (self.respond(calls, script_changes=changes),
              patch('scripts.learning_promotion.verify_code', side_effect=AssertionError('unexpected execution')),
              patch('scripts.learning_worker.run_model', side_effect=review) as checked,
              patch('scripts.learning_candidates.native_catalog_probe', return_value=interrupt)):
            with self.assertRaises(KeyboardInterrupt):
                self.run_item(job)
            self.assertNotEqual(before, tree_hash(self.skill))
            self.fact('later-feedback')
            self.run_item(job)
        self.assertEqual(len(calls), 1)
        checked.assert_called_once()
        self.assertEqual(tree_hash(self.skill), before)
        revision, = [r for r in learning.staged_candidates(self.state, limit=None) if r['id'] != 'fixture']
        self.assertEqual(revision['status'], 'rolled_back')
        self.assertFalse(revision['catalog']['verified'])

    def test_interrupted_repair_without_its_instruction_restores_original(self):
        def remove():
            with learning.connection(self.config) as writer:
                self.assertEqual(writer.execute("DELETE FROM observations WHERE session='owner'").rowcount, 1)
                writer.commit()

        self.publication(during_catalog=remove, missing_instruction=True, interrupt=True)

    def test_interrupted_repair_losing_support_restores_original(self):
        def retract():
            with learning.connection(self.config) as writer:
                writer.execute("DELETE FROM observations WHERE session='support'")
                writer.commit()

        self.publication(during_catalog=retract, expect_rollback=True, interrupt=True)

    def test_new_independent_correction_before_launch_replaces_unstarted_work(self):
        self.repeated()
        self.review()
        prior = self.pending()[0]
        third = self.fact('third')
        learning_after_turn.enqueue_observations(self.db, [third])
        self.db.commit()
        calls = []
        with self.respond(calls, draft=False):
            self.run_item(prior)
            self.assertEqual(calls, [])
            remaining, = self.pending()
            self.assertNotEqual(prior['id'], remaining['id'])
            self.assertEqual(self.problem()['improve']['queue_id'], remaining['id'])
            self.assertIn(third['id'], json.loads(remaining['row_ids']))
            self.run_item(remaining)
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.pending())

    def test_change_policy_before_review_does_not_claim_a_script_or_spend(self):
        self.repeated()
        self.rules.update(improve=False)
        self.enable()
        self.review()
        self.assertFalse(self.pending())
        self.assertFalse(self.db.execute("SELECT 1 FROM after_turn_attempts").fetchone())
        self.assert_no_scheduled_charge()

    def test_previously_handled_feedback_is_not_dispatched_again(self):
        rows = self.repeated()
        self.db.execute(learning_reflection.SCHEMA)
        learning_reflection._persist(self.db, 'seen', 'invoice', rows, {'status': 'nothing_to_save'})
        self.db.commit()
        self.review()
        self.assertEqual(self.pending(), [])
        self.assertFalse(self.db.execute("SELECT 1 FROM after_turn_attempts").fetchone())

    def test_new_confirmation_without_a_rule_keeps_the_unused_instruction(self):
        rows = self.repeated()
        self.review()
        self.assertIn('improve', self.problem())
        first, = self.pending()
        prior = self.problem()['evidence_hash']
        self.fact('extra', teach=False)
        self.assertNotEqual(prior, self.problem()['evidence_hash'])
        calls = []
        with self.respond(calls, draft=False):
            self.run_item(first)
            self.assertEqual(calls, [])
            self.review(2)
            self.assertEqual(len(self.pending()), 1)
            fresh, = self.pending()
            self.assertEqual(json.loads(fresh['row_ids']), [r['id'] for r in rows])
            self.assertEqual(self.problem()['improve']['queue_id'], fresh['id'])
            self.run_item(fresh)
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.pending())

    def mirror(self, rows, *, consumed=False):
        from scripts.learning_observations import evidence_witnesses

        for row in rows:
            origin, key = next(x for x in evidence_witnesses(row) if x[0] == 'session')
            learning.record(self.db, key, row['skill'], row['version'], origin, row['harness'], row['session'],
                            row['turn'], row['independent'], row['case_id'], row['kind'], row['excerpt'], True)
            if consumed:
                self.db.execute('UPDATE evidence SET consumed=1 WHERE witness=?', (key,))
        self.db.commit()

    def test_scheduled_improve_skips_only_receipts_owned_by_a_repair(self):
        rows = self.repeated()
        self.mirror(rows)

        def groups():
            return learning_batch._improve_groups(self.config, self.db, self.config['automation'])

        self.assertEqual(len(groups()[0]['rows']), 2)
        self.review()
        self.assertEqual(groups(), [])
        learning.record(self.db, 'outside', 'ledger', tree_hash(self.skill), 'session', 'codex',
                        'other', 'first', 'unrelated', None, 'correction', 'Compare both currencies.', True)
        self.assertEqual([r['witness'] for r in groups()[0]['rows']], ['outside'])
        calls = []
        with self.respond(calls, draft=False):
            self.run_item(self.pending()[0])
        self.assertEqual(len(calls), 1)
        self.assertEqual([r['witness'] for r in groups()[0]['rows']], ['outside'])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM evidence WHERE consumed=0").fetchone()[0], 3)

    def test_already_consumed_receipts_cannot_be_charged_as_new_observations(self):
        rows = self.repeated()
        self.mirror(rows, consumed=True)
        self.review()
        self.assertEqual(self.pending(), [])
        self.assertFalse(self.db.execute('SELECT 1 FROM after_turn_attempts').fetchone())
        self.assert_no_scheduled_charge()

    def assert_no_scheduled_charge(self):
        self.db.execute("UPDATE learning_automation_schedule SET next_due_at='2000-01-01T00:00:00Z'")
        self.db.commit()
        calls = []
        with self.respond(calls, draft=False):
            learning_batch.run_batch(self.config, self.db, update=self.fail)
        self.assertFalse(calls)

    def test_budget_wait_is_explained_without_spending_or_changing_the_queue(self):
        self.repeated()
        self.review()
        self.assertEqual(len(self.pending()), 1)
        job, = self.pending()
        self.db.executemany('INSERT INTO after_turn_attempts VALUES(?, ?, ?)',
                            [(f'used-{i}', learning_after_turn._stamp(None), i)
                             for i in range(learning_after_turn.MAX_ATTEMPTS_PER_WINDOW)])
        self.db.commit()
        self.db.execute('PRAGMA query_only=ON')
        self.assertIn('improve', self.problem())
        self.assertEqual(self.problem()['improve'],
                         {'status': 'pending', 'queue_id': job['id'], 'reason': 'attempt_budget'})
        self.assertEqual(self.pending(), [job])

    def strict(self, *, retract=False):
        self.rules.update(ab_before_apply=True)
        self.enable()
        rows = self.repeated()
        learning_after_turn.enqueue_observations(self.db, rows)
        self.db.commit()
        calls = []

        def audit(*args, **kwargs):
            calls.append('audit')
            if retract:
                self.db.execute("DELETE FROM observations WHERE id=?", (rows[1]['id'],))
                self.db.commit()
            return {'complete': True, 'comparisons': {}, 'resources': {'model_runs': 0, 'tokens': {'total': 0}}}

        inputs = {'train': [{'id': 'case'}], 'holdout': [{'id': 'control'}]}
        before = tree_hash(self.skill)
        with (patch.object(learning_periodic, 'review_inputs', return_value=(inputs, {})),
              patch.object(learning_periodic, '_cached_evaluation', side_effect=audit),
              patch.object(learning_periodic, '_training_signals', return_value={'case': ['signal']}),
              patch.object(learning_periodic, '_draft', return_value=None) as draft):
            result = learning_periodic.run_review(self.config, self.db, 1)
        self.assertEqual(calls, ['audit'], result)
        draft.assert_not_called()
        self.assertEqual(before, tree_hash(self.skill))
        item, = result['items']
        self.assertEqual(item['status'], 'audited', item)
        self.assertIn('problem', item)
        if retract:
            self.assertIn('changed', item['reason'])
        else:
            job, = self.pending()
            self.assertEqual(item['reflect_queue']['queue_id'], job['id'])
            self.assertEqual(self.problem()['improve']['queue_id'], job['id'])

    def test_strict_audit_can_finish_without_a_second_optimizer_for_the_same_problem(self):
        self.strict()

    def test_strict_audit_cannot_start_a_repair_after_retraction(self):
        self.strict(retract=True)

    def test_scheduled_first_does_not_spend_twice_or_create_an_after_turn_trigger(self):
        rows = self.repeated()
        self.mirror(rows)
        calls = []

        def run():
            self.db.execute("UPDATE learning_automation_schedule SET last_started_at='2000-01-01T00:00:00Z'")
            self.db.commit()
            return learning_batch.run_batch(self.config, self.db, update=self.fail)

        with self.respond(calls, draft=False):
            report = run()
            self.assertEqual(len(calls), 1, report)
            self.assertIn('repair', calls[0])
            self.assertEqual(self.pending(), [])
            self.assertTrue(self.problem()['persisted'])
            item, = self.db.execute("SELECT id FROM learning_batch_items WHERE operation='reflect'").fetchall()
            self.assertEqual(self.problem()['improve'], {'status': 'done', 'batch_item_id': item['id']})
            self.review()
            self.assertEqual(self.pending(), [])
            self.assertNotEqual(run()['status'], 'not_due')
            self.assertEqual(len(calls), 1)
        self.assertFalse(self.db.execute("SELECT 1 FROM after_turn_attempts").fetchone())

    def test_same_evidence_can_resume_an_unused_job_but_cannot_respend(self):
        rows = self.repeated()
        self.review()
        self.assertIn('improve', self.problem())
        job, = self.pending()
        self.db.execute("UPDATE observations SET kind='success' WHERE id=?", (rows[1]['id'],))
        self.db.commit()
        learning_problems.reconcile(self.db, self.config)
        self.assertFalse(self.pending())
        self.db.execute("UPDATE observations SET kind='correction' WHERE id=?", (rows[1]['id'],))
        self.db.commit()
        self.review(2)
        self.assertEqual([r['id'] for r in self.pending()], [job['id']])
        calls = []
        with self.respond(calls, draft=False):
            self.run_item(job)
        self.assertEqual(len(calls), 1)
        self.review(3)
        self.assertFalse(self.pending())

    def test_native_delivery_records_the_problem_before_the_first_periodic_visit(self):
        rows = self.repeated()
        jobs = learning_after_turn.enqueue_observations(self.db, rows)
        self.db.commit()
        calls = []
        with self.respond(calls, draft=False):
            self.run_item(jobs[0])
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.problem()['persisted'])
        self.assertEqual(self.problem()['improve']['queue_id'], jobs[0]['id'])
        self.db.execute("DELETE FROM observations WHERE kind='correction'")
        self.db.commit()
        self.assertEqual(self.problem()['state'], 'withdrawn')

    def test_native_delivery_pinned_before_first_review_defers_without_a_call(self):
        rows = self.repeated()
        jobs = learning_after_turn.enqueue_observations(self.db, rows)
        self.db.commit()
        learning_curator.pin(root=self.project, skill='ledger', source='.agents/skills/ledger')
        calls = []
        with self.respond(calls, draft=False):
            self.run_item(jobs[0])
        self.assertFalse(calls)
        self.assertFalse(self.pending())
        self.assertEqual(self.problem()['improve']['reason'], 'pinned')
        learning_curator.unpin(root=self.project, skill='ledger')
        self.review()
        self.assertEqual([r['id'] for r in self.pending()], [jobs[0]['id']])

    def test_scheduled_topics_share_one_problem_even_when_a_fact_is_withdrawn_during_the_first(self):
        rows = self.repeated()
        self.db.execute("UPDATE observations SET topic='totals' WHERE id=?", (rows[1]['id'],))
        self.db.execute("UPDATE learning_automation_schedule SET next_due_at='2000-01-01T00:00:00Z'")
        self.db.commit()
        calls = []

        def withdraw():
            self.db.execute('DELETE FROM observations WHERE id=?', (rows[0]['id'],))
            self.db.commit()

        with self.respond(calls, draft=False, before_reply=withdraw):
            learning_batch.run_batch(self.config, self.db, update=self.fail)
        self.assertEqual(len(calls), 1)
        self.assertIn('repair', calls[0])
        self.assertEqual(self.problem()['state'], 'monitoring')
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM learning_batch_items WHERE operation='reflect'").fetchone()[0], 1)

    def test_receipt_consumed_by_an_earlier_review_during_wait_cannot_start(self):
        rows = self.repeated()
        self.db.executemany("UPDATE observations SET case_id=? WHERE id=?",
                            [(r['session'], r['id']) for r in rows])
        rows = self.db.execute("SELECT * FROM observations WHERE kind='correction' ORDER BY id").fetchall()
        self.mirror(rows)
        self.review()
        self.assertEqual(len(self.pending()), 1)
        job, = self.pending()
        row = rows[0]
        learning_periodic._finish_training(
            self.db, {'name': 'ledger', 'latest': {'after_hash': row['version']}},
            {row['case_id']: {'id': f"observation:{row['id']}", 'note': learning_periodic._training_note(row)}})
        self.db.commit()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM evidence WHERE consumed=1").fetchone()[0], 1)
        calls = []
        with self.respond(calls, draft=False):
            report = self.run_item(job)
        self.assertFalse(calls, report)
        self.assertFalse(self.db.execute('SELECT 1 FROM after_turn_attempts').fetchone())

    def test_scheduled_mixed_topic_keeps_separate_work_without_repeating_the_repair(self):
        rows = self.repeated()
        self.db.execute("UPDATE observations SET topic='totals' WHERE id=?", (rows[1]['id'],))
        write_observation(self.db, 'codex', 'other', 'turn', 'later', 'correction', 'invoice', 'other',
                          excerpt='Always list reports by date.', bindings={},
                          details={'prompt': 'Organize reports.', 'answer': 'Reports in random order.',
                                   'review_turn': 'later', 'check': {'type': 'contains', 'value': 'date'}})
        other = self.db.execute("SELECT id FROM observations WHERE session='other'").fetchone()[0]

        def run():
            self.db.execute("UPDATE learning_automation_schedule SET last_started_at='2000-01-01T00:00:00Z'")
            self.db.commit()
            self.assertNotEqual(learning_batch.run_batch(self.config, self.db, update=self.fail)['status'], 'not_due')

        calls = []
        with self.respond(calls, draft=False):
            run()
            run()
        jobs = sorted((bool(c.get('repair')), [t['id'] for t in c['turns']]) for c in calls)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0], (False, [other]))
        self.assertTrue(jobs[1][0])
        self.assertTrue(set(jobs[1][1]) <= {r['id'] for r in rows})

    def test_owner_edit_after_scheduled_selection_cannot_turn_a_repair_into_ordinary_work(self):
        rows = self.repeated()
        self.db.execute("UPDATE observations SET topic='totals' WHERE id=?", (rows[1]['id'],))
        self.db.execute("UPDATE learning_automation_schedule SET last_started_at='2000-01-01T00:00:00Z'")
        self.db.commit()
        plan = learning_batch._plan

        def edit(*args, **kwargs):
            result = plan(*args, **kwargs)
            self.assertTrue(result)
            self.manifest.write_text(self.manifest.read_text() + 'Owner change.\n')
            return result

        calls = []
        with self.respond(calls, draft=False), patch.object(learning_batch, '_plan', side_effect=edit):
            report = learning_batch.run_batch(self.config, self.db, update=self.fail)
        self.assertFalse(calls)
        self.assertIn('changed', json.dumps(report))
        self.assertIn('Owner change.', self.manifest.read_text())
        self.db.execute("UPDATE learning_automation_schedule SET last_started_at='2000-01-01T00:00:00Z'")
        self.db.commit()
        with self.respond(calls, draft=False):
            learning_batch.run_batch(self.config, self.db, update=self.fail)
        self.assertFalse(calls)

    def test_second_reference_to_the_same_correction_does_not_reopen_either_scheduler(self):
        rows = self.repeated()
        row = rows[0]

        def run():
            self.db.execute("UPDATE learning_automation_schedule SET last_started_at='2000-01-01T00:00:00Z'")
            self.db.commit()
            self.assertNotEqual(learning_batch.run_batch(self.config, self.db, update=self.fail)['status'], 'not_due')

        calls = []
        with self.respond(calls, draft=False):
            run()
            key = self.problem()['evidence_hash']
            write_observation(self.db, row['harness'], row['session'], row['turn'], 'later-copy', row['kind'],
                              row['topic'], row['independent'], bindings={row['skill']: row['version']},
                              excerpt='Always include every requested invoice.', details=json.loads(row['details']))
            extra = self.db.execute("SELECT * FROM observations ORDER BY id DESC").fetchone()
            self.mirror([extra])
            self.assertEqual(self.problem()['evidence_hash'], key)
            run()
        self.assertEqual(len(calls), 1)
        self.assertEqual(learning_batch._improve_groups(self.config, self.db, self.config['automation']), [])

    def pause(self):
        from scripts.learning_defaults import PREFERENCES

        write_json(self.home / PREFERENCES, {'continuous_learning': False})
        self.assertTrue(learning.config_for(self.project)['continuous_disabled'])

    def test_owner_pause_before_manual_claim_cannot_admit_a_repair(self):
        from scripts.learning_scheduler_registry import InspectionStopped

        rows = self.repeated()
        learning_after_turn.enqueue_observations(self.db, rows)
        self.db.commit()
        project = learning_problems._projection

        def stop(*args, **kwargs):
            result = project(*args, **kwargs)
            self.pause()
            return result

        calls = []
        with self.respond(calls), patch.object(learning_problems, '_projection', side_effect=stop) as projection:
            try:
                self.run_item(self.pending()[0])
            except InspectionStopped:
                pass
        self.assertTrue(projection.called)
        self.assertFalse(calls)
        self.assertFalse(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_repair_jobs'").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM after_turn_attempts").fetchone())

    def test_pause_between_binding_and_reflection_spends_no_attempt(self):
        rows = self.repeated()
        learning_after_turn.enqueue_observations(self.db, rows)
        self.db.commit()
        reflect = learning_reflection.reflect

        def stop(*args, **kwargs):
            self.pause()
            return reflect(*args, **kwargs)

        calls = []
        with self.respond(calls), patch.object(learning_reflection, 'reflect', side_effect=stop) as runner:
            self.run_item(self.pending()[0])
        self.assertTrue(runner.called)
        self.assertFalse(calls)
        self.assertFalse(self.db.execute("SELECT 1 FROM after_turn_attempts").fetchone())

    def test_explicit_second_topic_owns_the_same_repair_as_the_next_schedule(self):
        rows = self.repeated()
        self.db.execute("UPDATE observations SET topic='totals' WHERE id=?", (rows[1]['id'],))
        self.db.commit()
        calls = []
        with self.respond(calls, draft=False):
            report = learning_batch.run_batch(self.config, self.db, reflect_topic='totals', update=self.fail)
            self.assertEqual(len(calls), 1, report)
            self.assertEqual([r['id'] for r in calls[0]['turns']], [rows[1]['id']])
            self.assertIn('repair', calls[0])
            self.db.execute("UPDATE learning_automation_schedule SET last_started_at='2000-01-01T00:00:00Z'")
            self.db.commit()
            learning_batch.run_batch(self.config, self.db, update=self.fail)
            self.review()
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.pending())

    def test_explicit_topic_stops_when_its_other_support_is_retracted(self):
        rows = self.repeated()
        self.db.execute("UPDATE observations SET topic='totals' WHERE id=?", (rows[1]['id'],))
        self.db.commit()
        plan = learning_batch._plan

        def retract(*args, **kwargs):
            result = plan(*args, **kwargs)
            self.assertTrue(result)
            self.db.execute("DELETE FROM observations WHERE id=?", (rows[1]['id'],))
            return result

        calls = []
        with self.respond(calls), patch.object(learning_batch, '_plan', side_effect=retract):
            report = learning_batch.run_batch(self.config, self.db, reflect_topic='invoice', update=self.fail)
        self.assertFalse(calls)
        self.assertIn('changed', json.dumps(report))
        self.assertEqual(self.problem()['state'], 'monitoring')

    def test_pinned_problem_cannot_start_a_repair(self):
        self.repeated()
        learning_curator.pin(root=self.project, skill='ledger', source='.agents/skills/ledger')
        result, = self.review()['items']
        self.assertEqual(self.pending(), [])
        self.assertEqual(result['reflect_queue']['reason'], 'pinned')
        self.assert_no_scheduled_charge()
        learning_curator.unpin(root=self.project, skill='ledger')
        self.review(2)
        self.assertEqual(len(self.pending()), 1)
