"""Exercise Codex CLI and Desktop turn attribution, review and publication."""
from contextlib import ExitStack, contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from itertools import product
import json
from pathlib import Path
from time import time
import unittest
from unittest.mock import patch

from scripts import learning, learning_batch, learning_codex_continuity as continuity, learning_desktop
from scripts import learning_publications, learning_tasks, learning_worker
from scripts.utils import tree_hash
from tests import isolated_home


SESSION = '018f61e1-7f6d-7ff5-a24c-be2f0f26ff01'
OWNER = '018f61e1-7f6d-7ff5-a24c-be2f0f26ff02'
GOAL = '018f61e1-7f6d-7ff5-a24c-be2f0f26ff03'
FINAL = '018f61e1-7f6d-7ff5-a24c-be2f0f26ff04'
PROMPT = 'Determine the normalized count of the synthetic fixture.'
ANSWER = 'The fixture has 12 entries after normalizing case and removing duplicates.'


def event(kind, **fields):
    return 'event_msg', {'type': kind, **fields}


def user_item(turn, kind, provenance, text):
    origin = {'type': provenance, **({'hook': False} if provenance == 'harness' else {})}
    return 'response_item', {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}],
                             'internal_chat_message_metadata_passthrough': {
                                 'turn_id': turn, 'content_item_kinds': [kind],
                                 'content_item_metadata': [{'provenance': origin}],
                             }}


class CodexGoalFixture(unittest.TestCase):
    effort = 'persistent'

    def setUp(self):
        self.home = self.enterContext(isolated_home())
        self.project = self.home / 'project'
        self.profile = self.home / '.codex'
        self.transcript = self.profile / 'sessions/2026/12/27' / f'rollout-2026-12-27T00-00-00-{SESSION}.jsonl'
        self.transcript.parent.mkdir(parents=True)
        self.enterContext(patch.dict('os.environ', CODEX_HOME=str(self.profile), PLUGIN_DATA=str(self.home / 'plugin')))
        self.enterContext(patch.object(learning, 'wake', side_effect=AssertionError('unexpected worker')))
        settings = self.project / learning.CONFIG
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({
            'schema_version': 1, 'enabled': True, 'sources': ['sessions'], 'selection': 'all',
            'automation': {'reflect': True, 'create': True, 'auto_apply': False, 'ab_before_apply': False,
                           'harnesses': {'codex': {'model': 'offline', 'codex_home': str(self.profile)}}},
        }))
        with redirect_stdout(StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        self.now = datetime.now(timezone.utc)
        self.hook = dict(hook_event_name='Stop', cwd=str(self.project), session_id=SESSION, turn_id=GOAL,
                         transcript_path=str(self.transcript), stop_hook_active=False)
        self.start = [('session_meta', dict(id=SESSION, source='vscode', originator='Codex Desktop',
                                           thread_source='user', cwd=str(self.project)))]

    def begin(self, turn, trigger, *, parent=None):
        return [event('task_started', turn_id=turn, root_turn_id=turn, started_at=int(self.now.timestamp()),
                      turn_attribution={'turn_id': turn, 'root_turn_id': turn, 'turn_trigger': trigger,
                                        'parent_turn_id': parent}),
                ('turn_context', {'turn_id': turn, 'cwd': str(self.project), 'effort': self.effort})]

    def end(self, turn, answer=ANSWER):
        return [('response_item', dict(type='message', role='assistant', phase='final_answer',
                                       content=[dict(type='output_text', text=answer)],
                                       internal_chat_message_metadata_passthrough={'turn_id': turn})),
                event('task_complete', turn_id=turn, root_turn_id=turn, last_agent_message=answer)]

    def status(self, value, *, objective=PROMPT):
        created = int(self.now.timestamp())
        return event('thread_goal_updated', threadId=SESSION,
                     goal=dict(threadId=SESSION, createdAt=created, updatedAt=created, objective=objective,
                               status=value, tokenBudget=1200, tokensUsed=0 if value == 'active' else 250,
                               timeUsedSeconds=0 if value == 'active' else 1))

    def write(self, records, *, append=True):
        with self.transcript.open('a' if append else 'w') as stream:
            for kind, data in records:
                stream.write(json.dumps(dict(timestamp=self.now.isoformat(), type=kind, payload=data)) + '\n')

    def root(self, *, status=True, typed=True):
        rows = self.start + self.begin(OWNER, 'composer')
        rows += [user_item(OWNER, 'user.text', 'user' if typed else 'harness', PROMPT)]
        if status:
            rows += [self.status('active')]
        return rows + self.end(OWNER, 'I started checking the synthetic fixture.')

    def goal(self, turn=GOAL, *, parent=None):
        # Goal turns have independent native root IDs and no UserPromptSubmit.
        return self.begin(turn, 'goal', parent=parent) + [
            user_item(turn, 'goal.internal_context', 'harness', '<codex_internal_context source="goal">')]

    def reconcile(self):
        return learning_desktop.reconcile(str(self.project), self.hook)

    def entries(self):
        with learning.connection(self.config) as db:
            return learning_tasks._entries(db, self.config)

    def poll(self):
        continuity.poll(self.config, self.config['state'] / 'journal.sqlite', time())


class CliTimeoutTests(CodexGoalFixture):
    def setUp(self):
        super().setUp()
        from tests.test_learning_capture import capture

        self.capture = capture
        self.enterContext(patch.object(capture, 'installed_user_plugin', return_value=True))
        self.enterContext(patch.object(capture, 'python_executable', return_value='python'))
        self.enterContext(patch.object(capture.subprocess, 'run', side_effect=self.run_hook))
        self.now += timedelta(seconds=2)
        self.start[0][1].update(originator='codex_exec', source='exec')
        self.hook.update(turn_id=OWNER)
        self.write(self.start + self.begin(OWNER, 'exec'))
        self.fail_stage = None
        self.fail_after_commit = None

    def run_hook(self, args, **kwargs):
        # Use the real hook, receipt protocol and journal. Only the child
        # process boundary (including its timeout) is simulated.
        payload = json.loads(kwargs.get('input', '{}'))
        stage = payload.get('role', args[3])
        if self.fail_stage == stage:
            raise self.capture.subprocess.TimeoutExpired(args, kwargs['timeout'])
        if stage == 'native-inventory':
            result = json.dumps(dict(root=str(self.project), versions=[], automation=True))
        else:
            self.assertEqual(args[3:], ['observe'])
            with patch.dict('os.environ', kwargs['env']), redirect_stdout(StringIO()) as output, \
                    patch.object(learning.sys, 'stdin', StringIO(kwargs['input'])):
                self.assertEqual(learning.main(['observe']), 0)
            result = output.getvalue()
            if self.fail_after_commit == stage:
                raise self.capture.subprocess.TimeoutExpired(args, kwargs['timeout'])
        return self.capture.subprocess.CompletedProcess(args, 0, stdout=result)

    def submit(self, fail, prompt=PROMPT):
        self.fail_stage = fail
        self.capture.capture(dict(self.hook, hook_event_name='UserPromptSubmit', prompt=prompt))
        self.fail_stage = None

    def finish(self, fail=None, prompt=PROMPT, *, provenance='user', terminal=ANSWER):
        answer, end = self.end(OWNER)
        self.write([user_item(OWNER, 'user.text', provenance, prompt), answer])
        self.fail_stage = fail
        self.capture.capture(dict(self.hook, last_assistant_message=ANSWER))
        self.fail_stage = None
        end[1]['last_agent_message'] = terminal
        self.write([end])
        self.hook.update(hook_event_name='SessionStart')

    def check_replay(self):
        self.write(self.begin(FINAL, 'exec') + [user_item(FINAL, 'user.text', 'user', 'Unrelated')] + self.end(FINAL))
        self.assertEqual(self.reconcile()['recovered'], 1)
        self.assertEqual(self.reconcile()['recovered'], 0)
        with learning.connection(self.config) as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT turn,excerpt FROM messages ORDER BY seq')],
                             [(OWNER, PROMPT), (OWNER, ANSWER)])
            attempt, = db.execute('SELECT client,origin,reason,tool_calls FROM outcome_attempts')
            self.assertEqual(tuple(attempt), ('codex_cli', 'cli_text', 'text_only', None))
            for table in ('request_starts', 'outcome_reads', 'pending_feedback'):
                self.assertFalse(db.execute('SELECT 1 FROM ' + table).fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM outcome_events WHERE kind='verdict'").fetchone())

    def test_inventory_timeout_on_submit(self):
        # Codex exec can flush task_started and turn_context before SessionStart.
        self.capture.capture(dict(self.hook, hook_event_name='SessionStart', turn_id=None))
        self.submit('native-inventory')
        self.finish()
        self.check_replay()

    def test_inventory_timeout_on_stop(self):
        self.capture.capture(dict(self.hook, hook_event_name='SessionStart', turn_id=None))
        self.submit(None)
        self.finish('native-inventory')
        self.check_replay()

    def test_observe_timeout_on_submit(self):
        self.submit('user')
        self.finish()
        self.check_replay()

    def test_observe_timeout_on_stop(self):
        self.submit(None)
        self.finish('assistant')
        self.check_replay()

    def test_submit_committed_before_timeout_keeps_one_prompt(self):
        self.fail_after_commit = 'user'
        self.submit(None)
        self.finish()
        self.check_replay()

    def test_stop_committed_before_timeout_keeps_its_live_attempt(self):
        self.submit(None)
        self.fail_after_commit = 'assistant'
        with patch.object(learning, 'wake'), patch('scripts.learning_scheduler.arm'):
            self.finish()
        self.assertEqual(self.reconcile()['recovered'], 0)
        with learning.connection(self.config) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT origin FROM outcome_attempts')], ['live'])
            self.assertFalse(db.execute('SELECT 1 FROM request_starts').fetchone())

    def test_repeated_stop_after_timeout_requires_native_completion(self):
        self.submit(None)
        self.finish('assistant')
        with patch.object(self.capture, 'inventory', side_effect=AssertionError('unexpected direct replay')):
            self.capture.capture(dict(self.hook, hook_event_name='Stop', last_assistant_message='Wrong answer'))
        self.assertEqual(self.reconcile()['recovered'], 0)
        with learning.connection(self.config) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT origin FROM outcome_attempts')], ['cli_text'])

    def test_repeated_submit_after_timeout_keeps_the_original_request(self):
        self.submit('native-inventory')
        with patch.object(self.capture, 'inventory', side_effect=AssertionError('unexpected direct replay')):
            self.submit(None, 'Different request')
        self.finish()
        self.check_replay()

    def test_missing_rollout_on_repeated_stop_cannot_supply_the_answer(self):
        self.submit(None)
        answer, terminal = self.end(OWNER)
        self.write([user_item(OWNER, 'user.text', 'user', PROMPT), answer])
        self.fail_stage = 'assistant'
        self.capture.capture(dict(self.hook, last_assistant_message=ANSWER))
        self.fail_stage = None
        with patch.object(learning, 'wake'), patch('scripts.learning_scheduler.arm'):
            self.capture.capture(dict(self.hook, transcript_path=None, last_assistant_message='Wrong repeat'))
        self.assertFalse(self.entries())
        self.capture.capture(dict(self.hook, last_assistant_message=ANSWER))
        self.assertFalse(self.entries())
        self.write([terminal])
        self.check_replay()

    def test_startup_without_a_timeout_skips_historical_message_text(self):
        self.write([user_item(OWNER, 'user.text', 'user', PROMPT)] + self.end(OWNER))
        self.hook.update(hook_event_name='SessionStart', turn_id=None)
        with patch.object(learning_desktop, '_visible_answer', side_effect=AssertionError('historical answer')):
            self.assertEqual(self.reconcile()['recovered'], 0)

    def test_no_timeout_does_not_authorize_an_import(self):
        self.submit(None)
        self.write([user_item(OWNER, 'user.text', 'user', PROMPT)] + self.end(OWNER))
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.assertFalse(self.entries())

    def test_inventory_timeout_without_submit_verification_leaves_the_gap(self):
        with patch.object(self.capture, 'reconcile', return_value={'status': 'scan_pending'}):
            self.submit('native-inventory')
        self.finish()
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.assertFalse(self.entries())

    def test_a_long_pending_prompt_needs_its_full_match(self):
        prompt = PROMPT * 30
        self.submit(None, prompt)
        self.finish('assistant', prompt)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('UPDATE task_prompts SET excerpt=excerpt || ?', (' other',)).rowcount, 1)
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.assertFalse(self.entries())

    def test_direct_capture_keeps_live_evidence_and_no_retry_state(self):
        self.submit(None)
        with patch.object(learning, 'wake') as wake, patch('scripts.learning_scheduler.arm'):
            self.finish()
            wake.assert_called_once()
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.assertFalse({'cli_submit', 'cli_timeout'} & learning_desktop._capture_state(self.profile, SESSION).keys())
        with learning.connection(self.config) as db:
            attempt, = db.execute('SELECT client,origin FROM outcome_attempts')
            self.assertEqual(tuple(attempt), ('codex_cli', 'live'))

    def test_changed_approval_does_not_replay_the_turn(self):
        self.submit('native-inventory')
        self.finish()
        stamp = learning_desktop._approval_stamp(self.config)
        with patch.object(learning_desktop, '_approval_stamp', return_value=stamp + 0.1):
            self.assertEqual(self.reconcile()['recovered'], 0)
        self.assertFalse(self.entries())

    def test_different_request_with_the_same_preview_is_not_the_timed_out_prompt(self):
        self.submit('native-inventory', PROMPT * 30 + ' one')
        self.finish(prompt=PROMPT * 30 + ' two')
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.assertFalse(self.entries())

    def test_untyped_input_is_not_replayed(self):
        self.submit('native-inventory')
        self.finish(provenance='harness')
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.assertFalse(self.entries())

    def test_terminal_must_correspond_to_the_answer(self):
        self.submit(None)
        self.finish('assistant', terminal='different')
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.assertFalse(self.entries())


class CodexContinuityTests(CodexGoalFixture):
    def test_cli_goal_recovers_the_request_after_its_answer_without_inventing_evidence(self):
        self.start[0][1].update(originator='codex_cli_rs', source='cli')
        self.write(self.root() + self.goal() + [self.status('complete')] + self.end(GOAL))
        with learning.connection(self.config) as db:
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings,excerpt) "
                       "VALUES ('codex',?,?,'assistant','{}',?)",
                       (SESSION, OWNER, 'I started checking the synthetic fixture.'))
        self.assertEqual(self.reconcile()['recovered'], 1)
        self.assertEqual(self.reconcile()['recovered'], 0)
        entry, = self.entries()
        self.assertEqual((entry['turn'], json.loads(entry['details'])['answer']), (OWNER, ANSWER))
        with learning.connection(self.config) as db:
            attempt, = db.execute('SELECT client,origin,reason,tool_calls FROM outcome_attempts')
            self.assertEqual(tuple(attempt), ('codex_cli', 'cli_text', 'text_only', None))
            self.assertEqual(db.execute("SELECT diagnostic FROM messages WHERE role='user'").fetchone()[0],
                             'Recovered CLI text only. No skill or tool evidence.')
            self.assertFalse(db.execute('SELECT 1 FROM outcome_reads').fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM outcome_events WHERE kind='verdict'").fetchone())

    def test_selected_checkpoint_opens_a_metadata_snapshot_before_reading_the_answer(self):
        self.write(self.root() + self.goal() + [self.status('paused')] + self.end(GOAL))
        self.assertEqual(self.reconcile()['recovered'], 1)
        profile = continuity._profile(self.config)
        stamp = continuity._current_stamp(self.config, profile)
        statements = []
        with learning.connection(self.config) as db:
            db.set_trace_callback(statements.append)
            result, _ = continuity._sources(db, self.config, profile, stamp, owners=[(SESSION, OWNER)])
            db.set_trace_callback(None)
            self.assertFalse(db.in_transaction)
        self.assertEqual(result, {(SESSION, OWNER): ANSWER})
        reads = [sql.lower() for sql in statements if 'from codex_continuations' in sql.lower()]
        self.assertNotIn('answer', reads[0])

    def test_selected_goal_tracks_its_own_rollout_and_home_during_input_verification(self):
        from scripts import learning_home

        self.write(self.root() + self.goal() + [self.status('paused')] + self.end(GOAL))
        self.assertEqual(self.reconcile()['recovered'], 1)
        entries = self.entries()
        with learning.connection(self.config) as db:
            current = continuity.checkpoint_guard(db, self.config, entries)
            self.assertTrue(current())
            self.assertFalse(db.in_transaction)
            home = {'selection': 'all', 'excluded_skills': ['local-only']}
            with patch.object(learning_home, 'home_configuration', return_value=home):
                self.assertFalse(current())
            self.assertTrue(current())
            self.write([self.status('active')])
            self.assertFalse(current())
            self.assertFalse(db.in_transaction)

    def test_only_one_owner_task_is_eligible_at_pause_or_completion(self):
        self.write(self.root() + self.goal() + self.end(GOAL, 'An unchecked intermediate report.'))
        self.assertEqual(self.reconcile()['recovered'], 1)
        self.assertEqual(self.entries(), [])
        self.write(self.goal(FINAL) + [self.status('paused')] + self.end(FINAL)[:1])
        self.reconcile()
        self.assertEqual(self.entries(), [])
        # The Stop callback precedes task_complete. The existing timer can
        # observe the terminal without a fresh owner prompt or callback.
        self.write(self.end(FINAL)[1:])
        self.poll()
        entries = self.entries()
        self.assertEqual([(r['session'], r['turn']) for r in entries], [(SESSION, OWNER)])
        self.assertEqual(json.loads(entries[0]['details'])['answer'], ANSWER)
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.poll()
        self.assertEqual(self.entries(), entries)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM outcome_attempts').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT count(*) FROM pending_feedback').fetchone()[0], 0)

    def test_completed_checkpoint_is_withdrawn_on_native_clear(self):
        self.write(self.root() + self.goal() + [self.status('complete')] + self.end(GOAL))
        self.reconcile()
        self.assertEqual(json.loads(self.entries()[0]['details'])['answer'], ANSWER)
        self.write([user_item('auto-compact-1', 'user.goal', 'harness',
                              '<codex_internal_context source="user_goal">\nUser cleared the goal.\n</codex_internal_context>')])
        # The planner also refuses stale input before the next timer tick.
        self.assertEqual(self.entries(), [])
        self.poll()
        self.assertEqual(self.entries(), [])

    def test_equal_objective_outside_owner_turn_does_not_authorize_continuation(self):
        self.write(self.root(status=False) + [self.status('active')] + self.goal() +
                   [self.status('complete')] + self.end(GOAL))
        self.assertEqual(self.reconcile()['recovered'], 1)
        entries = self.entries()
        self.assertEqual(len(entries), 1)
        self.assertNotEqual(json.loads(entries[0]['details'])['answer'], ANSWER)
        with learning.connection(self.config) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='codex_continuations'").fetchone())

    def test_bad_terminal_cannot_certify_continue_or_delegated_output(self):
        for parent, error in ((None, 'cancelled'), (OWNER, None)):
            with self.subTest(parent=parent, error=error):
                terminal = self.end(GOAL)
                terminal[-1][1]['error'] = error
                self.write(self.root() + self.goal(parent=parent) + [self.status('complete')] + terminal, append=False)
                self.reconcile()
                self.assertEqual(self.entries(), [])
                with learning.connection(self.config) as db:
                    db.execute('DELETE FROM codex_recovery_cursor')

    def test_cli_exec_origin_uses_same_owner_task(self):
        rows = self.root() + self.goal() + [self.status('complete')] + self.end(GOAL)
        rows[0][1].update(originator='codex_exec', source='exec')
        self.write(rows)
        self.assertEqual(self.reconcile()['recovered'], 1)
        entries = self.entries()
        self.assertEqual([(r['turn'], json.loads(r['details'])['answer']) for r in entries], [(OWNER, ANSWER)])

    def test_fork_and_app_resume_cannot_create_a_second_task(self):
        resume = self.begin(FINAL, 'app_update_resume') + self.end(FINAL)
        rows = self.root() + self.goal() + [self.status('complete')] + self.end(GOAL) + resume
        rows[0][1]['forked_from_id'] = OWNER
        self.write(rows)
        self.assertEqual(self.reconcile()['status'], 'transcript_rejected')
        self.assertEqual(self.entries(), [])
        del rows[0][1]['forked_from_id']
        self.write(rows, append=False)
        self.assertEqual(self.reconcile()['recovered'], 1)
        self.assertEqual([r['turn'] for r in self.entries()], [OWNER])

    def test_interrupted_goal_cannot_masquerade_as_a_pause_checkpoint(self):
        self.write(self.root() + self.goal() + self.end(GOAL)[:1] +
                   [event('turn_aborted', turn_id=GOAL, root_turn_id=GOAL, reason='interrupted'),
                    self.status('paused')])
        self.reconcile()
        self.assertEqual(self.entries(), [])

    def test_returning_to_the_same_goal_reuses_the_owner_and_queued_checkpoint(self):
        self.write(self.root() + self.goal() + [self.status('paused')] + self.end(GOAL, 'A partial count of 11.'))
        self.reconcile()
        first, = self.entries()
        with learning.connection(self.config) as db:
            queued, = db.execute('SELECT id,source_turn FROM after_turn_queue').fetchall()
        self.write([self.status('active')] + self.goal(FINAL))
        self.poll()
        self.assertEqual(self.entries(), [])
        self.write([self.status('complete')] + self.end(FINAL))
        self.poll()
        second, = self.entries()
        self.assertEqual(second['independent'], first['independent'])
        self.assertEqual(json.loads(second['details'])['answer'], ANSWER)
        with learning.connection(self.config) as db:
            self.assertEqual(tuple(db.execute('SELECT id,source_turn FROM after_turn_queue').fetchone()), tuple(queued))

    def test_replays_a_pre_continuity_cursor_without_new_attempts(self):
        rows = self.root() + self.goal() + [self.status('complete')] + self.end(GOAL)
        self.write(rows)
        with patch.object(learning, 'wake'):
            learning.observe(self.project, 'codex', SESSION, OWNER, 'user', PROMPT, [])
            learning.observe(self.project, 'codex', SESSION, OWNER, 'assistant',
                             'I started checking the synthetic fixture.', [])
        with learning_desktop._native_rollout(self.hook, SESSION, str(self.project), self.profile) as (_, size, native):
            stamp = learning_desktop._approval_stamp(self.config)
            legacy_source = continuity.digest(f'{native}:{self.config["fingerprint"]}:{stamp}')
        with learning.connection(self.config) as db:
            db.execute(learning_desktop.CURSOR)
            db.execute('INSERT INTO codex_recovery_cursor VALUES (?,?,?,?)', (legacy_source, size, GOAL, '{}'))
        self.assertEqual(self.reconcile()['recovered'], 0)
        self.assertEqual(json.loads(self.entries()[0]['details'])['answer'], ANSWER)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM outcome_attempts').fetchone()[0], 1)


class CodexContinuationPublicationTests(unittest.TestCase):
    """Use recorded event shapes, controlled reviews and a disposable catalog double."""

    def test_existing_outcome_and_diff_reviews_apply_creation_and_revision_once(self):
        for client, mode, effort, existing in product(
                ('cli', 'desktop'), ('ordinary', 'goal', 'restored'), ('medium', 'persistent'), (False, True)):
            with self.subTest(client=client, mode=mode, effort=effort, revision=existing):
                with self.delivery(client, effort, existing) as (delivery, probe):
                    self.record_result(delivery, probe, client, mode, existing)
                    self.check_publication(delivery, probe, existing, early=mode != 'ordinary')

    def test_scheduled_pass_can_still_take_a_completed_goal_before_early_review(self):
        for existing in (False, True):
            with self.subTest(revision=existing), self.delivery('desktop', 'persistent', existing) as fixture:
                delivery, probe = fixture
                self.record_result(delivery, probe, 'desktop', 'goal', existing)
                self.check_publication(delivery, probe, existing, early=False)

    @contextmanager
    def delivery(self, client, effort, existing, *, publish=True):
        from tests.test_learning_deliverables import DeliverableTests

        with isolated_home(), ExitStack() as stack:
            delivery = DeliverableTests()
            stack.callback(delivery.doCleanups)
            delivery.setUp()
            delivery.request = ('Report on the supplied ledger of account owners. '
                                'Include both counts and the percentage for 9 accepted out of 12.')
            delivery.old = 'For the supplied account ledger, calculate the percentage of accepted owners.'
            delivery.current_instruction = delivery.old
            probe = CodexGoalFixture()
            probe.effort = effort
            probe.project = delivery.project
            probe.profile = Path.home() / '.codex'
            probe.transcript = probe.profile / 'sessions/2026/12/27' / f'rollout-2026-12-27T00-00-00-{SESSION}.jsonl'
            probe.transcript.parent.mkdir(parents=True)
            stack.enter_context(patch.dict('os.environ', CODEX_HOME=str(probe.profile),
                                           PLUGIN_DATA=str(probe.profile / 'plugin')))
            delivery.policy['automation']['harnesses']['codex']['codex_home'] = str(probe.profile)
            delivery.policy['automation']['auto_apply'] = publish
            delivery.policy['automation']['after_turn'] = {'enabled': True}
            delivery.enable(native=False, existing=existing)
            probe.config = delivery.config
            probe.now = datetime.now(timezone.utc)
            origin, source = ('codex_exec', 'exec') if client == 'cli' else ('Codex Desktop', 'vscode')
            probe.start = [('session_meta', dict(id=SESSION, source=source, originator=origin,
                                                thread_source='user', cwd=str(probe.project)))]
            probe.hook = dict(hook_event_name='Stop', cwd=str(probe.project), session_id=SESSION, turn_id=OWNER,
                              transcript_path=str(probe.transcript), stop_hook_active=False)
            yield delivery, probe

    def record_result(self, delivery, probe, client, mode, existing):
        # A CLI exec records an ordinary pair directly. Autonomous Goal turns
        # continue a composer request and do not submit a second user prompt.
        ordinary = mode == 'ordinary'
        if not ordinary:
            # Finish the initial scheduled pass before the first Goal wake.
            self.assertEqual(delivery.batch()['items'], [])
        trigger = 'exec' if ordinary and client == 'cli' else 'composer'
        initial = delivery.answer if ordinary else 'I started checking the counts.'
        rows = probe.start + probe.begin(OWNER, trigger)
        rows.append(user_item(OWNER, 'user.text', 'user', delivery.request))
        if not ordinary:
            rows.append(probe.status('active', objective=delivery.request))
        probe.write(rows + probe.end(OWNER, initial))
        if ordinary or existing:
            learning.observe(probe.project, 'codex', SESSION, OWNER, 'user', delivery.request, [])
            learning.observe(probe.project, 'codex', SESSION, OWNER, 'assistant', initial,
                             learning.source_inventory(delivery.config) if existing else [],
                             capture_facts={'journal': {'client': f'codex_{client}'}})
        self.assertEqual(probe.reconcile()['recovered'], int(not ordinary and not existing))
        if not ordinary:
            self.assertEqual(probe.entries(), [])
            if mode == 'restored':
                probe.write(probe.goal() + [probe.status('paused', objective=delivery.request)]
                            + probe.end(GOAL, 'I am checking the numerator.'))
                probe.reconcile()
                self.assertEqual([row['turn'] for row in probe.entries()], [OWNER])
                probe.hook.update(hook_event_name='SessionStart', turn_id=GOAL)
                probe.reconcile()
                probe.write([probe.status('active', objective=delivery.request)])
            # Stop can run before the terminal arrives. The registered reader
            # must finish attribution without an extra owner turn.
            probe.hook.update(hook_event_name='Stop', turn_id=FINAL)
            terminal = probe.end(FINAL, delivery.answer)
            probe.write(probe.goal(FINAL) + [probe.status('complete', objective=delivery.request)] + terminal[:1])
            probe.reconcile()
            self.assertEqual(probe.entries(), [])
            probe.write(terminal[1:])
            probe.poll()

        entry, = probe.entries()
        self.assertEqual((entry['session'], entry['turn']), (SESSION, OWNER))
        details = json.loads(entry['details'])
        self.assertEqual((details['prompt'], details['answer']), (delivery.request, delivery.answer))
        self.assertEqual(bool(details.get('continuation')), not ordinary)
        attempt, = delivery.db.execute('SELECT client,origin,reason FROM outcome_attempts')
        recovered = not (ordinary or existing)
        self.assertEqual(attempt['client'], f'codex_{client}')
        self.assertEqual(attempt['origin'], f'{client}_text' if recovered else 'live')
        if recovered:
            self.assertEqual(attempt['reason'], 'text_only')
            self.assertFalse(delivery.db.execute('SELECT 1 FROM outcome_reads').fetchone())
            label = 'CLI' if client == 'cli' else 'Desktop'
            self.assertEqual([r[0] for r in delivery.db.execute('SELECT diagnostic FROM messages')],
                             [f'Recovered {label} text only. No skill or tool evidence.'] * 2)

    def review_queue(self, delivery):
        # A resumed Goal replaces its unclaimed checkpoint. Consume the final
        # answer through that exact wake, before the next scheduled batch.
        queued, = delivery.db.execute('SELECT * FROM after_turn_queue').fetchall()
        self.assertEqual((queued['source_harness'], queued['source_session'], queued['source_turn']),
                         ('codex', SESSION, OWNER))
        self.assertEqual(queued['status'], 'pending')
        self.assertTrue(queued['witness'].endswith(':' + continuity.digest(delivery.answer)))

        def consume():
            return learning_batch.run_batch(delivery.config, delivery.db, update=self.fail, after_turn_id=queued['id'])

        report = consume()
        self.assertEqual(report.get('trigger'), {'kind': 'after_turn', 'queue_id': queued['id'],
                                                 'queue_status': 'done', 'after_turn_attempts': 1})
        self.assertEqual(consume()['status'], 'no_evidence')
        return report

    def check_publication(self, delivery, probe, existing, *, early):
        before = tree_hash(delivery.skill) if existing else None
        report = self.review_queue(delivery) if early else delivery.batch(2)
        calls = ['reflect', 'outcome', 'review', 'catalog']
        self.assertEqual(delivery.calls, calls, report['items'])
        outcome, review = learning_worker.run_model.call_args_list
        task, = json.loads(outcome.args[0].splitlines()[-1])
        self.assertEqual((task['id'], task['request'], task['answer']),
                         (delivery.task_id, delivery.request, delivery.answer))
        notes = json.loads(review.args[0].split('\n', 1)[1])['task_evidence']
        self.assertIn(f'Task {delivery.task_id} answer: {delivery.answer}', notes)
        lesson = delivery.lesson()
        self.assertEqual(lesson['verification_status'], 'applied_checked')
        self.assertEqual(lesson['source_ids'], [delivery.task_id])
        candidate, = learning.staged_candidates(delivery.config['state'])
        self.assertEqual(candidate['kind'], 'revision' if existing else 'new')
        self.assertEqual(tree_hash(delivery.skill), candidate['candidate_hash'])
        text = (delivery.skill / 'SKILL.md').read_text()
        self.assertEqual(text.count('Show both counts alongside the percentage.'), 1)
        if existing:
            self.assertIn(delivery.old, text)
            self.assertIn('<!-- keep -->', text)
        self.assertEqual(probe.reconcile()['recovered'], 0)
        probe.poll()
        self.assertEqual(delivery.batch(9)['items'], [])
        self.assertEqual(delivery.calls, calls)
        self.assertEqual(tree_hash(delivery.skill), candidate['candidate_hash'])
        publications = learning_publications.list_pending_publications(delivery.config['state'])
        published, = [event for group in publications for event in group['events']]
        self.assertEqual((published['before_hash'], published['after_hash']), (before, candidate['candidate_hash']))
        for table in ('outcome_attempts', 'learning_lessons'):
            self.assertEqual(delivery.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 1)

    def test_restoring_a_goal_cannot_grant_publication(self):
        for client, existing in product(('cli', 'desktop'), (False, True)):
            with self.subTest(client=client, revision=existing), \
                    self.delivery(client, 'persistent', existing, publish=False) as (delivery, probe):
                before = tree_hash(delivery.skill) if existing else None
                self.record_result(delivery, probe, client, 'restored', existing)
                self.review_queue(delivery)
                draft, = learning.staged_candidates(delivery.config['state'])
                self.assertEqual(draft['status'], 'staged')
                self.assertNotIn('catalog', delivery.calls)
                self.assertEqual(tree_hash(delivery.skill) if delivery.skill.exists() else None, before)
                self.assertEqual(learning_publications.list_pending_publications(delivery.config['state']), [])

    def test_cancelled_cleared_or_unlinked_continuations_cannot_publish(self):
        for client, mode in product(('cli', 'desktop'),
                                    ('cancelled', 'cleared', 'resume_interrupted_task', 'app_update_resume')):
            with self.subTest(client=client, mode=mode), self.delivery(client, 'persistent', False) as fixture:
                delivery, probe = fixture
                owner = probe.start + probe.begin(OWNER, 'composer')
                owner.append(user_item(OWNER, 'user.text', 'user', delivery.request))
                if mode in ('cancelled', 'cleared'):
                    owner.append(probe.status('active', objective=delivery.request))
                    probe.write(owner + probe.end(OWNER, 'I started checking the counts.') + probe.goal())
                    if mode == 'cancelled':
                        probe.write([event('turn_aborted', turn_id=GOAL, root_turn_id=GOAL, reason='interrupted'),
                                     probe.status('paused', objective=delivery.request)])
                    else:
                        probe.write([probe.status('complete', objective=delivery.request)]
                                    + probe.end(GOAL, delivery.answer))
                        probe.reconcile()
                        self.assertEqual(len(probe.entries()), 1)
                        probe.write([user_item('auto-compact-1', 'user.goal', 'harness',
                                               '<codex_internal_context source="user_goal">\n'
                                               'User cleared the goal.\n</codex_internal_context>')])
                else:
                    aborted = event('turn_aborted', turn_id=OWNER, root_turn_id=OWNER, reason='interrupted')
                    probe.write(owner + [aborted] + probe.begin(GOAL, mode) + probe.end(GOAL, delivery.answer))
                probe.hook.update(turn_id=GOAL)
                self.assertEqual(probe.reconcile()['status'], 'reconciled')
                probe.poll()
                self.assertEqual(probe.entries(), [])
                self.assertEqual(delivery.batch()['items'], [])
                self.assertEqual(delivery.calls, [])
                self.assertFalse(delivery.skill.exists())
                self.assertEqual(learning_publications.list_pending_publications(delivery.config['state']), [])
