"""Boundary regressions for native Codex Goal continuity. All data is synthetic."""
from hashlib import sha256
from contextlib import redirect_stdout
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
        # Preserve adapter state and the actual journal protocol. Replace
        # only process transport, interpreter selection and skill inventory.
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
