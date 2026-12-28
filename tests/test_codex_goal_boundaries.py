"""Boundary regressions for native Codex Goal continuity. All data is synthetic."""
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
import sys
from unittest.mock import patch

from tests import test_learning_codex_continuity as fixture
from tests.test_learning_capture import capture
from scripts import learning, learning_activity, learning_after_turn, learning_tasks, learning_task_review


SESSION, OWNER, GOAL, FINAL = fixture.SESSION, fixture.OWNER, fixture.GOAL, fixture.FINAL
ANSWER = fixture.ANSWER
A = 'The synthetic sample contained twelve records.'
B = 'The synthetic sample contained thirteen records.'
NEXT = '018f61e1-7f6d-7ff5-a24c-be2f0f26ff05'


def result_key(answer):
    source = json.dumps(('codex', SESSION, OWNER)).encode()
    return learning_activity.PREFIX + sha256(source).hexdigest() + ':' + sha256(answer.encode()).hexdigest()


class NativeGoalBoundaryTests(fixture.CodexGoalFixture):
    def queue(self):
        with learning.connection(self.config) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='after_turn_queue'").fetchone():
                return []
            return [dict(row) for row in db.execute('SELECT * FROM after_turn_queue ORDER BY id')]

    def linked(self):
        return [json.loads(row['details']) for row in self.entries()
                if json.loads(row['details']).get('continuation')]

    def direct(self, prompt=fixture.PROMPT):
        with patch.object(learning, 'wake'):
            learning.observe(self.project, 'codex', SESSION, OWNER, 'user', prompt, [])
            learning.observe(self.project, 'codex', SESSION, OWNER, 'assistant',
                             'I started checking the synthetic fixture.', [])

    def finish(self, root):
        self.write(root + self.goal() + [self.status('complete')] + self.end(GOAL))
        self.reconcile()
        self.poll()

    def test_owner_can_finish_goal_in_the_same_turn(self):
        self.write(self.root()[:-2] + [self.status('complete')] + self.end(OWNER, ANSWER))
        self.assertEqual(self.reconcile()['recovered'], 1)
        self.poll()
        self.assertEqual([row['answer'] for row in self.linked()], [ANSWER])
        self.assertEqual([row['witness'] for row in self.queue()], [result_key(ANSWER)])

    def test_owner_pause_waits_for_matching_terminal(self):
        self.write(self.root()[:-2] + [self.status('paused')] + self.end(OWNER, A)[:1])
        self.reconcile()
        self.assertEqual(self.queue(), [])
        self.write(self.end(OWNER, A)[1:])
        self.poll()
        self.assertEqual([row['answer'] for row in self.linked()], [A])
        self.assertEqual([row['witness'] for row in self.queue()], [result_key(A)])

    def test_disagreeing_owner_terminal_cannot_qualify_as_a_checkpoint(self):
        self.write(self.root()[:-2] + [self.status('complete')] + self.end(OWNER, A)[:1] + self.end(OWNER, B)[1:])
        self.reconcile()
        self.poll()
        self.assertEqual(self.entries(), [])
        self.assertEqual(self.queue(), [])

    def test_owner_terminal_must_match_before_a_later_continuation(self):
        root = self.root()
        root[-1][1]['last_agent_message'] = B
        self.finish(root)
        self.assertEqual(self.entries(), [])
        self.assertEqual(self.queue(), [])

    def test_other_turns_answer_cannot_complete_the_owner(self):
        root = self.root()
        root[-2][1]['internal_chat_message_metadata_passthrough']['turn_id'] = NEXT
        self.finish(root)
        self.assertEqual(self.entries(), [])
        self.assertEqual(self.queue(), [])

    def test_cli_owner_terminal_after_saved_creation_is_recovered_once(self):
        rows = self.root()
        rows[0][1].update(originator='codex_exec', source='exec')
        self.write(rows[:-1])
        self.reconcile()
        self.write(rows[-1:])
        self.poll()
        self.assertEqual(self.entries(), [])
        self.write(self.goal() + [self.status('complete')] + self.end(GOAL))
        self.poll()
        self.reconcile()
        self.assertEqual([row['answer'] for row in self.linked()], [ANSWER])
        self.assertEqual([row['witness'] for row in self.queue()], [result_key(ANSWER)])
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT count(*) FROM outcome_attempts').fetchone()[0], 1)

    def test_owner_failure_after_direct_stop_cannot_authorize_final(self):
        self.direct()
        root = self.root()
        root[-1][1]['error'] = 'synthetic owner failure'
        self.finish(root)
        self.assertEqual(self.linked(), [])
        self.assertEqual(self.queue(), [])

    def test_incomplete_owner_without_journal_pair_cannot_enqueue(self):
        root = self.root()
        del root[-2]  # No owner assistant result, despite an apparent terminal.
        self.finish(root)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0], 0)
        self.assertEqual(self.queue(), [])

    def test_owner_started_by_an_agent_is_not_a_user_grant(self):
        root = self.root()
        root[1][1]['initiating_agent_path'] = 'child'
        self.finish(root)
        self.assertEqual(self.linked(), [])
        self.assertEqual(self.queue(), [])

    def test_delegated_terminal_is_not_owner_completion(self):
        root = self.root()
        root[-1][1]['initiating_agent_path'] = 'child'
        self.finish(root)
        self.assertEqual(self.linked(), [])
        self.assertEqual(self.queue(), [])

    def test_existing_journal_must_agree_with_the_typed_owner_request(self):
        self.direct('Describe a different synthetic fixture instead of calculating its count.')
        self.finish(self.root())
        self.assertEqual(self.linked(), [])
        self.assertEqual(self.queue(), [])

    def test_owner_match_uses_the_conclusion_beyond_the_shared_preview(self):
        prefix = fixture.PROMPT * 15
        self.direct(prefix + ' Include archived records.')
        objective = prefix + ' Exclude archived records.'
        root = self.root()
        root[-4] = fixture.user_item(OWNER, 'user.text', 'user', objective)
        root[-3] = self.status('active', objective=objective)
        self.write(root + self.goal() + [self.status('complete', objective=objective)] + self.end(GOAL))
        self.reconcile()
        self.assertEqual(self.linked(), [])
        self.assertEqual(self.queue(), [])

    def test_conflicting_native_objective_must_not_link_to_owner(self):
        # The context item was present only in the first Goal turn of the native sample.
        # Its absence in later turns is not a mismatch.
        actual = ('response_item', {
            'type': 'function_call_output', 'namespace': 'agent', 'name': 'goal_objective',
            'output': 'Summarize an unrelated synthetic dataset.',
            'internal_chat_message_metadata_passthrough': {'turn_id': GOAL},
        })
        rows = self.goal()
        rows.insert(2, actual)
        self.write(self.root() + rows + [self.status('complete')] + self.end(GOAL))
        self.reconcile()
        self.assertEqual(self.linked(), [])
        self.assertEqual(self.queue(), [])

    def enable_improvement(self):
        from datetime import datetime, timezone

        path = self.project / learning.CONFIG
        policy = json.loads(path.read_text())
        policy['automation']['improve'] = True
        path.write_text(json.dumps(policy))
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        self.now = datetime.now(timezone.utc)
        return policy

    def test_owner_file_check_does_not_certify_or_suppress_the_next_answer(self):
        from scripts import learning_task_receipts
        from tests.test_learning_task_files import DISTINCT, FILTER_ROWS

        self.enable_improvement()
        (self.project / 'evals').mkdir()
        (self.project / 'outputs').mkdir()
        request = DISTINCT.replace('input.json', 'evals/input.json').replace('result.json', 'outputs/result.json')
        (self.project / 'evals/input.json').write_text(json.dumps(FILTER_ROWS))
        with patch.object(learning, 'wake'):
            learning.observe(self.project, 'codex', SESSION, OWNER, 'user', request, [])
            (self.project / 'outputs/result.json').write_text(json.dumps(['toast', 'watermelon']))
            cmd = ("""jq '[.[] | select(.status == "failed") | .name] | unique' """
                   """evals/input.json > outputs/result.json""")
            native = dict(command=cmd, output='', cwd=str(self.project), exit_code=0, start=1, end=2)
            event = dict(tool='command', completed=True, status='unknown', id='fixture-output', native_command=native)
            learning.observe(self.project, 'codex', SESSION, OWNER, 'assistant', 'First output.', [],
                             tool_events=[event])
        with learning.connection(self.config) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT status FROM task_checks')], ['verified'])
            self.assertIn(('codex', SESSION, OWNER), learning_task_receipts.checked_tasks(db, self.config))
        self.write(self.start + self.begin(OWNER, 'composer') + [
            fixture.user_item(OWNER, 'user.text', 'user', request), self.status('active', objective=request)
        ] + self.end(OWNER, 'First output.') + self.goal() + [
            self.status('complete', objective=request)] + self.end(GOAL, 'Separate follow-up explanation.'))
        self.reconcile()
        entry, = self.entries()
        details = json.loads(entry['details'])
        self.assertEqual(details['answer'], 'Separate follow-up explanation.')
        self.assertTrue(entry['independent'].startswith('prompt:'))
        self.assertNotIn('native_result', details)
        (self.project / 'outputs/result.json').write_text('[]')
        self.assertEqual(self.entries(), [])

    def test_current_home_exclusion_holds_a_saved_goal_before_the_timer_runs(self):
        from scripts import learning_home

        policy = self.enable_improvement()
        self.finish(self.root())
        self.assertEqual([x['answer'] for x in self.linked()], [ANSWER])
        with learning.connection(self.config) as db:
            item, = learning_tasks.plan(db, self.config, focus=('codex', SESSION, OWNER), scope_hash='fixture')
        policy.update(scope='home', exclude=['local-only'])
        (self.home / learning.CONFIG).parent.mkdir(parents=True, exist_ok=True)
        (self.home / learning.CONFIG).write_text(json.dumps(policy))
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(['enable', str(self.home)]), 0)
        home = learning_home.home_configuration(self.config)
        self.assertIn('local-only', home['excluded_skills'])
        self.assertEqual(learning.config_for(self.project)['fingerprint'], self.config['fingerprint'])
        self.assertEqual(self.entries(), [])
        with learning.connection(self.config) as db, self.assertRaises(ValueError):
            learning_tasks.validate(db, self.config, item['rows'])

    def test_goal_lookup_rechecks_home_after_the_query_before_reading_answer_or_rollout(self):
        from scripts import learning_desktop, learning_home

        self.finish(self.root())
        home = {'selection': 'all'}
        loaded = []
        with learning.connection(self.config) as db:
            # SQLite evaluates the first row during execute, before row_factory.
            db.create_function('read_body', 1, lambda text: loaded.append(True) or text)
            db.execute('CREATE TEMP VIEW codex_continuations AS SELECT session,owner,grant,source,native_turn,'
                       'read_body(answer) AS answer FROM main.codex_continuations')

            def exclude(statement):
                if 'from codex_continuations' in statement.lower():
                    home['excluded_skills'] = ['local-only']

            db.set_trace_callback(exclude)
            with (patch.object(learning_home, 'home_configuration', return_value=home),
                  patch.object(learning_desktop, '_desktop_rollout', wraps=learning_desktop._desktop_rollout) as opened):
                entries = learning_tasks._entries(db, self.config)
            self.assertTrue(home.get('excluded_skills'))
            self.assertEqual((opened.call_count, loaded, entries), (0, [], []))
        self.assertEqual([x['answer'] for x in self.linked()], [ANSWER])

    def test_goal_rechecks_do_not_rediscover_skills_under_the_journal_lock(self):
        from scripts import learning_home

        policy = self.enable_improvement()
        self.finish(self.root())
        policy.update(scope='home')
        (self.home / learning.CONFIG).parent.mkdir(parents=True, exist_ok=True)
        (self.home / learning.CONFIG).write_text(json.dumps(policy))
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(['enable', str(self.home)]), 0)
        self.assertIsNotNone(learning_home.home_configuration(self.config))
        with learning.connection(self.config) as db:
            inventories = []
            select = learning.selected_skills

            def track(*args, **kwargs):
                if db.in_transaction:
                    inventories.append(args[2])
                return select(*args, **kwargs)

            with patch.object(learning, 'selected_skills', track):
                item, = learning_tasks.plan(db, self.config, focus=('codex', SESSION, OWNER))
            self.assertEqual(json.loads(item['rows'][0]['details'])['answer'], ANSWER)
            self.assertEqual(inventories, [])

    def test_home_changes_while_checking_rollout_under_writer_lock(self):
        from contextlib import contextmanager
        from scripts import learning_desktop, learning_home

        self.finish(self.root())
        home = {'selection': 'all'}
        original = learning_desktop._desktop_rollout
        with learning.connection(self.config) as db:
            @contextmanager
            def open_rollout(*args, **kwargs):
                with original(*args, **kwargs) as result:
                    if db.in_transaction:
                        home['excluded_skills'] = ['local-only']
                    yield result

            with (patch.object(learning_home, 'home_configuration', return_value=home),
                  patch.object(learning_desktop, '_desktop_rollout', open_rollout)):
                self.assertEqual(learning_tasks.plan(db, self.config, focus=('codex', SESSION, OWNER)), [])
            self.assertTrue(home.get('excluded_skills'))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='task'").fetchone()[0], 0)
        self.assertEqual([x['answer'] for x in self.linked()], [ANSWER])

    def test_goal_write_rechecks_home_after_wait_including_a_correction_with_goal_context(self):
        from scripts import learning_home
        from scripts.learning_scheduler_registry import WorkerInspection

        correction = fixture.user_item(FINAL, 'user.text', 'user', 'That count was wrong. Recheck the duplicates.')
        self.write(self.root() + self.goal() + [self.status('complete')] + self.end(GOAL) +
                   self.begin(FINAL, 'composer') + [correction] + self.end(FINAL, 'The corrected count is thirteen.'))
        self.reconcile()
        for turn, queued in ((OWNER, False), (OWNER, True), (FINAL, False)):
            with self.subTest(turn=turn, queued=queued), learning.connection(self.config) as db:
                home = {'selection': 'all'}

                def exclude(statement):
                    if statement.lstrip().upper().startswith('BEGIN'):
                        home['excluded_skills'] = ['local-only']

                db.set_trace_callback(exclude)
                with patch.object(learning_home, 'home_configuration', return_value=home):
                    if queued:
                        row = db.execute('SELECT * FROM after_turn_queue WHERE source_turn=?', (OWNER,)).fetchone()
                        reader = WorkerInspection(db, lambda: True)
                        items = learning_activity.plan(self.config, db, row, 'fixture', None, reader=reader)
                        self.assertEqual(db.execute('SELECT row_ids FROM after_turn_queue WHERE id=?',
                                                    (row['id'],)).fetchone()[0], '[]')
                    else:
                        items = learning_tasks.plan(db, self.config, focus=('codex', SESSION, turn))
                self.assertTrue(home.get('excluded_skills'))
                self.assertEqual(items, [])
                self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='task'").fetchone()[0], 0)
                db.rollback()
        self.assertEqual([x['answer'] for x in self.linked()], [ANSWER])
        with learning.connection(self.config) as db:
            item, = learning_tasks.plan(db, self.config, focus=('codex', SESSION, FINAL))
            self.assertEqual(json.loads(item['rows'][0]['details'])['previous_dialogue']['answer'], ANSWER)

    def test_goal_queue_rechecks_home_when_a_reader_delays_commit(self):
        self.check_blocked_goal_commit(clear=False)

    def test_goal_queue_rechecks_unread_clear_when_a_reader_delays_commit(self):
        self.check_blocked_goal_commit(clear=True)

    def check_blocked_goal_commit(self, *, clear):
        from contextlib import closing
        import sqlite3
        from scripts import learning_home
        from scripts.learning_scheduler_registry import InspectionStopped, WorkerInspection

        self.finish(self.root())
        pending, = self.queue()
        home = {'selection': 'all'}
        with (closing(sqlite3.connect(self.config['state'] / 'journal.sqlite')) as other,
              patch.object(learning_home, 'home_configuration', return_value=home),
              self.assertRaises(InspectionStopped), learning.connection(self.config) as db):
            reader = WorkerInspection(db, lambda: True)
            item, = learning_activity.plan(self.config, db, pending, 'fixture', None, reader=reader)
            self.assertEqual(json.loads(item['rows'][0]['details'])['answer'], ANSWER)
            other.execute('BEGIN')
            other.execute('SELECT COUNT(*) FROM observations').fetchone()

            def withdraw(_):
                if clear:
                    self.write([fixture.event('thread_goal_cleared', threadId=SESSION)])
                else:
                    home['excluded_skills'] = ['local-only']
                other.rollback()

            with patch('scripts.learning_scheduler_registry.time.sleep', side_effect=withdraw) as waiting:
                reader.commit()
        waiting.assert_called_once()
        self.assertEqual(self.queue(), [pending])
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='task'").fetchone()[0], 0)
            if clear:
                self.assertEqual(learning_tasks._entries(db, self.config), [])
                return
            reader = WorkerInspection(db, lambda: True)
            self.assertEqual(len(learning_activity.plan(self.config, db, pending, 'fixture', None, reader=reader)), 1)
            reader.commit()
            # A later unrelated commit has no dependency on that Goal.
            with patch.object(learning_home, 'home_configuration', return_value=home):
                db.execute('BEGIN')
                reader.commit()

    def test_scheduled_goal_claim_rechecks_before_consuming_the_deadline(self):
        from scripts import learning_batch, learning_home, learning_reflection
        from scripts.learning_scheduler_registry import InspectionStopped

        self.finish(self.root())
        pending, = self.queue()
        home = {'selection': 'all'}

        def exclude(statement):
            if statement.lstrip().startswith('INSERT INTO learning_batch_items'):
                home['excluded_skills'] = ['local-only']

        with patch.object(learning_reflection, 'reflect', return_value={'status': 'nothing_to_save'}) as reflect:
            with (patch.object(learning_home, 'home_configuration', return_value=home),
                  self.assertRaises(InspectionStopped), learning.connection(self.config) as db):
                db.set_trace_callback(exclude)
                learning_batch.run_batch(self.config, db, update=self.fail)
            self.assertTrue(home.get('excluded_skills'))
            reflect.assert_not_called()
            self.assertEqual(self.queue(), [pending])
            with learning.connection(self.config) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='task'").fetchone()[0], 0)
                learning_batch.run_batch(self.config, db, update=self.fail)
            reflect.assert_called_once()
            row, = reflect.call_args.args[3]
            self.assertEqual(json.loads(row['details'])['answer'], ANSWER)

    def test_unavailable_home_does_not_remove_a_goal_exclusion(self):
        from scripts import learning_desktop

        policy = self.enable_improvement()
        self.finish(self.root())
        settings = self.home / learning.CONFIG
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps(dict(policy, scope='home', exclude=['local-only'])))
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(['enable', str(self.home)]), 0)
        marker = learning.learning_state(self.home) / 'enabled'
        original = learning.read_learning_config

        def unavailable(root):
            if root == self.home:
                raise PermissionError('synthetic read failure')
            return original(root)

        with patch.object(learning_desktop, '_desktop_rollout', wraps=learning_desktop._desktop_rollout) as opened:
            for path in (settings, marker):
                with self.subTest(path=path.name):
                    saved = path.read_bytes()
                    try:
                        path.write_text('{')
                        self.assertEqual(self.entries(), [])
                    finally:
                        path.write_bytes(saved)
            with patch.object(learning, 'read_learning_config', unavailable):
                self.assertEqual(self.entries(), [])
            opened.assert_not_called()
        settings.write_text(json.dumps(dict(policy, scope='home')))
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(['enable', str(self.home)]), 0)
        self.assertEqual([x['answer'] for x in self.linked()], [ANSWER])

    def pause(self, text=ANSWER):
        self.write(self.root() + self.goal() + [self.status('paused')] + self.end(GOAL, text))
        self.reconcile()
        row, = self.queue()
        self.assertEqual((row['witness'], row['source_turn'], row['status']),
                         (result_key(text), OWNER, 'pending'))
        return row

    def resume(self):
        self.write([self.status('active')] + self.goal(FINAL))
        self.poll()
        self.assertEqual(self.entries(), [])

    def complete(self, text=ANSWER):
        self.write([self.status('complete')] + self.end(FINAL, text))
        self.poll()
        self.poll()
        self.assertEqual([x['answer'] for x in self.linked()], [text])
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM outcome_attempts').fetchone()[0], 1)

    def test_same_result_after_unclaimed_pause_gets_one_pending_wake(self):
        original = self.pause()
        self.resume()
        with learning.connection(self.config) as db:
            row = db.execute('SELECT * FROM after_turn_queue').fetchone()
            self.assertEqual(learning_activity.plan(self.config, db, row, 'fixture', None), [])
            self.assertEqual(learning_after_turn.status(db)['attempts_24h'], 0)
        suppressed, = self.queue()
        self.assertEqual((suppressed['status'], suppressed['row_ids']), ('done', '[]'))
        self.complete()
        self.assertEqual([(r['witness'], r['status']) for r in self.queue()],
                         [(original['witness'], 'pending')])

    def mark_processed(self, row):
        # Materialize the real task and reserve its budget, modelling only the worker's completion.
        with learning.connection(self.config) as db:
            planned, = learning_activity.plan(self.config, db, row, 'fixture', None)
            entry, = planned['rows']
            payload = json.loads(entry['details'])
            self.assertEqual(row['witness'], result_key(payload['answer']))
            ids = db.execute('SELECT row_ids FROM after_turn_queue WHERE id=?', (row['id'],)).fetchone()[0]
            self.assertEqual(json.loads(ids), [entry['id']])
            self.assertEqual(learning_after_turn.reserve_attempt(db, row['witness'], 7), 'reserved')
            db.execute("UPDATE after_turn_queue SET status='done', batch_id=7, attempt_batch_id=7 "
                       "WHERE id=?", (row['id'],))

    def test_charged_pause_is_not_replayed_for_same_text(self):
        first = self.pause()
        self.mark_processed(first)
        self.resume()
        self.complete()
        self.assertEqual([(r['witness'], r['status']) for r in self.queue()], [(result_key(ANSWER), 'done')])
        with learning.connection(self.config) as db:
            self.assertEqual(learning_after_turn.status(db)['attempts_24h'], 1)

    def test_changed_result_after_charged_pause_gets_new_key(self):
        old = 'Earlier synthetic count was eleven.'
        self.mark_processed(self.pause(old))
        self.resume()
        self.complete()
        self.assertEqual([(r['witness'], r['status']) for r in self.queue()],
                         [(result_key(old), 'done'), (result_key(ANSWER), 'pending')])

    def test_stale_wake_cannot_consume_or_retire_its_replacement(self):
        old = self.pause(A)
        self.resume()
        self.complete(B)
        with learning.connection(self.config) as db:
            self.assertEqual(learning_activity.plan(self.config, db, old, 'fixture', None), [])
            self.assertEqual(learning_after_turn.status(db)['attempts_24h'], 0)
        current, = self.queue()
        self.assertEqual((current['id'], current['status'], current['witness']),
                         (old['id'], 'pending', result_key(B)))
        self.mark_processed(current)

    def test_long_result_must_not_be_reviewed_as_a_truncated_preview(self):
        prefix = 'The sample appeared correct after the first pass. ' * 18
        text = prefix + 'Final check failed. Discard the preliminary count.'
        self.write(self.root() + self.goal() + [self.status('complete')] + self.end(GOAL, text))
        self.reconcile()
        result, = self.linked()
        self.assertEqual(result['answer'], text)
        row, = self.queue()
        self.assertEqual(row['witness'], result_key(text))

    def test_oversize_result_is_withheld_instead_of_truncated(self):
        self.write(self.root() + self.goal() + [self.status('complete')] + self.end(GOAL, 'x' * 65537))
        self.reconcile()
        self.assertEqual(self.entries(), [])
        self.assertEqual(self.queue(), [])

    def test_followup_correction_can_see_the_previous_completed_result(self):
        correction = fixture.user_item(FINAL, 'user.text', 'user', 'That count was wrong. Recheck the duplicates.')
        self.write(self.root() + self.goal() + [self.status('complete')] + self.end(GOAL) +
                   self.begin(FINAL, 'composer') + [correction] + self.end(FINAL, 'The corrected count is thirteen.'))
        self.reconcile()
        by_turn = {row['turn']: json.loads(row['details']) for row in self.entries()}
        self.assertIn(OWNER, by_turn)
        self.assertEqual(by_turn[FINAL].get('previous_dialogue', {}).get('answer'), ANSWER,
                         'The correction lost the actual result even though both exchanges were retained.')

    def test_return_to_first_checkpoint_cannot_dispatch_under_intermediate_result_key(self):
        self.pause(A)
        self.write([self.status('active')] + self.goal(FINAL))
        self.poll()
        with learning.connection(self.config) as db:
            row = db.execute('SELECT * FROM after_turn_queue').fetchone()
            self.assertEqual(learning_activity.plan(self.config, db, row, 'fixture', None), [])
        self.write([self.status('paused')] + self.end(FINAL, B))
        self.poll()
        self.write([self.status('active')] + self.goal(NEXT) + [self.status('complete')] + self.end(NEXT, A))
        self.poll()
        self.poll()
        with learning.connection(self.config) as db:
            self.assertEqual(learning_after_turn.status(db)['attempts_24h'], 0)
            rows = db.execute("SELECT * FROM after_turn_queue WHERE status='pending'").fetchall()
            dispatched = []
            for row in rows:
                planned = learning_activity.plan(self.config, db, row, 'fixture', None)
                for item in planned:
                    entry, = item['rows']
                    answer = json.loads(entry['details'])['answer']
                    dispatched.append((row['witness'][-64:], answer))
            self.assertEqual(dispatched, [(sha256(A.encode()).hexdigest(), A)])

    def test_direct_owner_and_followup_retain_the_verified_final_answer_until_clear(self):
        # Preserve adapter state and the journal protocol. This test drives
        # both sides of the scheduler tick explicitly.
        requests = []

        def run(python, script, project, args, stage, timeout, *, payload=None, receipt=False):
            if stage == 'inventory':
                return dict(root=str(self.project), versions=[], automation=True)
            self.assertEqual(args, ['observe'])
            requests.append(stage)
            version = '2' if payload.get('role') else '1'
            out = StringIO()
            with patch.dict(os.environ, SKILLCRAFT_CAPTURE_RECEIPT=version), \
                    patch('sys.stdin', StringIO(json.dumps(payload))), redirect_stdout(out):
                self.assertEqual(learning.main(args), 0)
            return json.loads(out.getvalue())

        self.enterContext(patch.object(capture, 'installed_user_plugin', return_value=True))
        self.enterContext(patch.object(capture, 'python_executable', return_value=sys.executable))
        self.enterContext(patch.object(capture, 'run_capture', side_effect=run))
        self.enterContext(patch.object(learning, 'wake'))
        self.enterContext(patch('scripts.learning_scheduler.arm'))

        def direct(turn, text, answer, *, create=False):
            self.write(self.begin(turn, 'composer'))
            submit = dict(self.hook, hook_event_name='UserPromptSubmit', turn_id=turn, prompt=text)
            self.assertEqual(capture.capture(submit), 0)
            self.write([fixture.user_item(turn, 'user.text', 'user', text)])
            if create:
                self.write([self.status('active')])
            self.write(self.end(turn, answer)[:1])
            self.assertEqual(capture.capture(dict(self.hook, turn_id=turn, last_assistant_message=answer)), 0)
            self.write(self.end(turn, answer)[1:])

        self.write(self.start)
        direct(OWNER, fixture.PROMPT, 'Starting the checks.', create=True)
        self.assertEqual(self.entries(), [])
        self.assertEqual(requests, ['reconcile', 'prompt', 'stop'])
        self.write(self.goal() + self.end(GOAL, 'An unfinished count.')[:1])
        requests.clear()
        self.assertEqual(capture.capture(dict(self.hook, last_assistant_message='An unfinished count.')), 0)
        self.assertEqual(requests, ['reconcile'])
        self.write(self.end(GOAL, 'An unfinished count.')[1:])
        self.write(self.goal(FINAL) + [self.status('complete')] + self.end(FINAL))
        self.poll()
        self.assertEqual([x['answer'] for x in self.linked()], [ANSWER])
        correction = 'Fix the display to put the identifier before the count.'
        direct(NEXT, correction, 'Sample N has twelve unique records.')
        # A worker can get here before the next idle tick has consumed
        # task_complete. Do not freeze a correction without its context.
        with learning.connection(self.config) as db:
            self.assertEqual(learning_tasks.plan(db, self.config, focus=('codex', SESSION, NEXT),
                                                 scope_hash='fixture'), [])
            wake = db.execute('SELECT * FROM after_turn_queue WHERE source_turn=?', (NEXT,)).fetchone()
            self.assertEqual(learning_activity.plan(self.config, db, wake, 'fixture', None), [])
        self.poll()
        with learning.connection(self.config) as db:
            row = db.execute('SELECT status, row_ids FROM after_turn_queue WHERE id=?', (wake['id'],)).fetchone()
            self.assertEqual(tuple(row), ('pending', '[]'))
            self.assertEqual(learning_after_turn.status(db)['attempts_24h'], 0)
            item, = learning_tasks.plan(db, self.config, focus=('codex', SESSION, NEXT), scope_hash='fixture')
            learning_tasks.validate(db, self.config, item['rows'])
            evidence = learning_task_review.task_evidence(item['rows'])
            current, = [e for e in evidence if e['request'] == correction]
            self.assertEqual(current.get('previous_dialogue', {}).get('answer'), ANSWER)
            self.assertFalse(db.execute("SELECT 1 FROM observations WHERE kind='correction'").fetchone())
            self.assertIn('possible_correction', db.execute(
                'SELECT topic FROM after_turn_queue WHERE source_turn=?', (NEXT,)).fetchone()[0])
        self.write([fixture.event('thread_goal_cleared', threadId=SESSION)])
        for poll in (False, True):
            if poll:
                self.poll()
            with learning.connection(self.config) as db, self.assertRaises(ValueError):
                learning_tasks.validate(db, self.config, item['rows'])

    def test_interrupted_and_resumed_without_changing_result_stays_one_task(self):
        self.pause(A)
        self.write([self.status('active')] + self.goal(FINAL) + [
            fixture.event('turn_aborted', turn_id=FINAL, root_turn_id=FINAL, reason='interrupted'),
            self.status('paused')])
        self.poll()
        self.assertEqual(self.entries(), [])
        self.write([self.status('active')] + self.goal(NEXT) + [self.status('complete')] + self.end(NEXT, A))
        self.poll()
        self.poll()
        entry, = self.entries()
        self.assertEqual((entry['turn'], json.loads(entry['details'])['answer']), (OWNER, A))
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM outcome_attempts').fetchone()[0], 1)
            self.assertEqual(learning_after_turn.status(db)['pending'], 1)
