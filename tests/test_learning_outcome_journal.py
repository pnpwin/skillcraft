"""Per-turn evidence is local, replay-safe and independent of Reflect scheduling."""
from contextlib import closing, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning
from scripts.learning_automation import automatic_policy
from scripts.utils import write_json


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.dict(os.environ, {learning.INTERNAL: '0'}))
        self.project = self.home / 'work'
        self.project.mkdir()
        self.wake = self.enterContext(patch.object(learning, 'wake'))
        for name in ('one', 'two'):
            skill = self.project / '.agents' / 'skills' / name
            skill.mkdir(parents=True)
            (skill / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: Check the sample.\n---\nRead it.\n')
        self.policy = automatic_policy('project', 'codex', 'test-model')
        self.policy['automation'].update(auto_apply=False, ab_before_apply=False,
                                         permissions={'capture': True, 'background': False})
        self.enable()
        self.loaded = sorted(learning.source_inventory(self.config), key=lambda item: item['path'])

    def cli(self, *args, payload=None):
        output = StringIO()
        with redirect_stdout(output), patch('sys.stdin', StringIO(json.dumps(payload))), \
                patch.dict(os.environ, {'SKILLCRAFT_CAPTURE_RECEIPT': '2'}):
            self.assertEqual(learning.main(list(args)), 0)
        return json.loads(output.getvalue())

    def enable(self):
        write_json(self.project / learning.CONFIG, self.policy)
        self.cli('enable', str(self.project))
        self.config = learning.config_for(self.project)
        self.path = self.config['state'] / 'journal.sqlite'

    def turn(self, turn, *, prompt='Check a sample.', loaded=(), target=None, events=None, facts=None,
             session='s', profile=None, harness='codex', repeat=1):
        for i in range(repeat):
            self.assertEqual(learning.observe(self.project, harness, session, turn, 'user', prompt, [],
                                              hermes_home=profile, target_turn=target, defer_feedback=True), i == 0)
            self.assertEqual(learning.observe(self.project, harness, session, turn, 'assistant', 'A possible answer.',
                                              loaded, hermes_home=profile, tool_events=events,
                                              capture_facts={'journal': facts or {}}), i == 0)

    def report(self):
        return self.cli('status', str(self.project))['turn_capture']

    def test_long_turn_last_failure_and_delivery_identity(self):
        events = [{'id': f'call-{i}', 'tool': 'read', 'status': 'ok'} for i in range(128)]
        events.append({'id': 'last', 'tool': 'read', 'status': 'error', 'result_sample': 'private-result'})
        self.turn('long', events=events, loaded=self.loaded[:1], repeat=3)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='tool'").fetchone()[0], 129)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outcome_events WHERE kind='action'").fetchone()[0], 129)
            error, = db.execute("SELECT event_id FROM outcome_events WHERE status='error'")
            self.assertEqual(error[0], sha256(b'last').hexdigest())
        report = self.report()
        self.assertEqual((report['completed_turns'], report['duplicate_deliveries'], report['unknown_outcomes']),
                         (1, 2, 1))
        self.assertEqual(report['tool_errors'], 1)
        self.assertEqual(report['attributed_tasks'], 0)

    def test_versions_follow_the_read_and_missing_evidence_stays_unknown(self):
        first = self.loaded[0]
        Path(first['path']).write_text(Path(first['path']).read_text() + 'New instruction.\n')
        second = learning.source_inventory(self.config)
        second = next(item for item in second if item['path'] == first['path'])
        self.turn('before', loaded=[first], facts={'reads': [dict(first, id='read-old')]})
        self.turn('after', loaded=[second], facts={'reads': [dict(second, id='read-new')]})
        self.turn('missing', loaded=[{'path': first['path'], 'hash': second['hash']}])
        with learning.connection(self.config) as db:
            rows = db.execute('SELECT skill,version FROM outcome_reads ORDER BY rowid').fetchall()
            self.assertEqual([tuple(row) for row in rows],
                             [('one', first['snapshot_hash']), ('one', second['snapshot_hash']), ('one', None)])
            self.assertEqual(db.execute("SELECT bindings FROM messages WHERE turn='before' AND role='assistant'").fetchone()[0], '{}')
        self.assertEqual(self.report()['reasons']['missing_snapshot'], 1)

    def test_attempts_and_late_correction_keep_prior_result_without_per_skill_credit(self):
        self.turn('work', loaded=self.loaded)
        self.turn('ok', prompt='I verified it works.', target='work')
        self.turn('fix', prompt='Fix the sample.', target='work', loaded=self.loaded, repeat=3)
        self.turn('confirmed', prompt='I verified it works.', target='fix')
        with learning.connection(self.config) as db:
            row = db.execute("SELECT * FROM outcome_results WHERE attempts=2").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual((row['first_result'], row['current_result'], row['first_pass']),
                             ('success', 'success', 0))
            self.assertEqual([r[0] for r in db.execute(
                "SELECT status FROM outcome_events WHERE kind='verdict' ORDER BY seq")],
                ['success', 'correction', 'success'])
        report = self.report()
        self.assertEqual((report['attempts'], report['tasks'], report['applications']), (4, 3, 2))
        self.assertEqual((report['late_corrections'], report['ambiguous_tasks'], report['attributed_tasks']),
                         (1, 1, 0))

    def test_same_text_does_not_link_tasks_but_a_native_id_does(self):
        for session in ('s', 'other'):
            for index in range(4):
                facts = {'task_id': 'same-native-id'} if index >= 2 else {}
                self.turn(str(index), session=session, facts=facts)
        self.assertEqual((self.report()['tasks'], self.report()['attempts']), (6, 8))

    def test_disputed_reads_only_check_exclusions(self):
        from scripts.learning_defaults import PREFERENCES

        write_json(self.home / PREFERENCES, {'exclude': ['one']})
        for harness in ('codex', 'opencode', 'hermes'):
            profile = self.profile('pending') if harness == 'hermes' else None
            self.assertTrue(learning.observe(self.project, harness, 's', 'omit', 'user', 'Prompt.', [],
                                             hermes_home=profile))
            status = {}
            self.assertFalse(learning.observe(self.project, harness, 's', 'omit', 'assistant', 'Answer.', [],
                                              capture_facts={'journal': {'exclude_candidates': [self.loaded[0]]}},
                                              hermes_home=profile, receipt=status))
            self.assertEqual(status['reason'], 'excluded')
            self.turn('allowed', harness=harness, profile=profile,
                      facts={'exclude_candidates': [self.loaded[1]]})
            config = learning.config_for(self.project, hermes_home=profile)
            with learning.connection(config) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM messages WHERE turn='omit'").fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_reads').fetchone()[0], 0)

    def copy_profile(self, source, copy):
        shutil.copytree(source, copy)
        with self.assertRaisesRegex(ValueError, 'confirm-project'):
            learning.config_for(self.project, hermes_home=copy)
        self.cli('--hermes-home', str(copy), 'confirm-project', str(self.project))

    def test_paused_metrics_do_not_admit_observations_from_a_stale_copy(self):
        first = self.profile('first')
        self.turn('work', harness='hermes', profile=first, loaded=self.loaded[:1],
                  events=[{'id': 'tool', 'tool': 'read', 'status': 'ok'}])
        learning.import_hermes(self.project, first)
        other = self.home / 'copied'
        self.copy_profile(first, other)
        self.policy['automation']['continuous_learning']['track_reuse_after_patch'] = False
        self.enable()
        self.cli('--hermes-home', str(other), 'enable', str(self.project), '--auto-import')
        with learning.connection(self.config) as db:
            total = db.execute('SELECT COUNT(*) FROM observations').fetchone()[0]
        self.assertGreater(total, 0)
        result = learning.import_hermes(self.project, other)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM observations').fetchone()[0], total)
        self.assertEqual(result['reason'], 'duplicate_profile')

    def test_metrics_initially_off_still_bind_one_delivery_identity(self):
        self.policy['automation']['continuous_learning']['track_reuse_after_patch'] = False
        self.enable()
        first = self.profile('first')
        self.turn('work', harness='hermes', profile=first, loaded=self.loaded[:1],
                  events=[{'id': 'tool', 'tool': 'read', 'status': 'ok'}])
        learning.import_hermes(self.project, first, completed_session='s', automatic=True)
        other = self.home / 'copied'
        self.copy_profile(first, other)
        self.cli('--hermes-home', str(other), 'enable', str(self.project), '--auto-import')
        result = learning.import_hermes(self.project, other, completed_session='s', automatic=True)
        self.assertEqual(result.get('reason'), 'duplicate_profile')
        self.assertEqual(self.report()['status'], 'disabled')
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_attempts').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 2)

    def test_disabling_outcome_tracking_cannot_reuse_another_profiles_stubs(self):
        first, second = self.profile('first'), self.profile('second')
        for profile in (first, second):
            self.turn('same', harness='hermes', profile=profile, loaded=self.loaded[:1])
        learning.import_hermes(self.project, first, completed_session='s', automatic=True)
        config_for = learning.config_for

        def policy(*args, **kwargs):
            config = config_for(*args, **kwargs)
            if kwargs.get('hermes_home') == second:
                return {**config, 'continuous_disabled': True}
            return config

        with patch.object(learning, 'config_for', side_effect=policy):
            for _ in range(2):
                learning.import_hermes(self.project, second, completed_session='s', automatic=True)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(DISTINCT session) FROM messages').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_attempts').fetchone()[0], 1)
        learning.import_hermes(self.project, second, completed_session='s', automatic=True)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 4)
            self.assertEqual(db.execute('SELECT COUNT(DISTINCT user_seq) FROM outcome_attempts').fetchone()[0], 2)

    def test_paused_mirror_retracts_deleted_feedback_and_attempts_without_copying_new_ones(self):
        profile = self.profile('original')
        self.turn('work', loaded=self.loaded[:1], harness='hermes', profile=profile)
        self.turn('check', prompt='I verified it works.', target='work', harness='hermes', profile=profile)
        learning.import_hermes(self.project, profile)
        self.assertEqual(self.report()['attributed_tasks'], 1)
        self.turn('not-copied', loaded=self.loaded[:1], harness='hermes', profile=profile)
        original = learning.config_for

        def paused(*args, **kwargs):
            config = original(*args, **kwargs)
            return {**config, 'continuous_disabled': True}

        for turn, count in (('check', 1), ('work', 0)):
            with learning.connection(original(self.project, hermes_home=profile)) as db:
                db.execute('DELETE FROM messages WHERE turn=?', (turn,))
            with patch.object(learning, 'config_for', side_effect=paused):
                learning.import_hermes(self.project, profile)
            report = self.report()
            self.assertEqual((report['completed_turns'], report['attributed_tasks']), (count, 0))

    def test_enabling_source_journal_does_not_duplicate_either_kind_of_session_stub(self):
        # The destination has receipts, while neither profile has a journal ID yet.
        with learning.connection(self.config):
            pass
        original = learning.config_for

        def paused(*args, **kwargs):
            config = original(*args, **kwargs)
            return {**config, 'continuous_disabled': True} if kwargs.get('hermes_home') else config

        with patch.object(learning, 'config_for', side_effect=paused), \
                patch('scripts.learning_journal_schema.ensure'):
            profiles = [self.profile(name) for name in ('first', 'second')]
            for profile in profiles:
                self.turn('old', loaded=self.loaded[:1], harness='hermes', profile=profile)
                learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        with learning.connection(self.config) as db:
            before = list(db.execute('SELECT session,seq FROM messages ORDER BY seq'))
            self.assertEqual(len(before), 4)
            self.assertEqual(len({row[0] for row in before}), 2)
        for profile in profiles:
            self.turn('new', loaded=self.loaded[:1], harness='hermes', profile=profile)
            for _ in range(2):
                learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        with learning.connection(self.config) as db:
            self.assertEqual(list(db.execute("SELECT session,seq FROM messages WHERE turn='old' ORDER BY seq")),
                             before)
            self.assertEqual(db.execute('SELECT COUNT(DISTINCT session) FROM messages').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT COUNT(DISTINCT user_seq) FROM outcome_attempts').fetchone()[0], 2)

    def test_source_removal_keeps_remaining_shared_messages_scoped(self):
        first, second = self.profile('first'), self.profile('second')
        self.turn('same', harness='hermes', profile=first, loaded=self.loaded[:1])
        learning.import_hermes(self.project, first, completed_session='s', automatic=True)
        with learning.connection(self.config) as db:
            prior = db.execute('SELECT user_seq,answer_seq FROM outcome_attempts').fetchone()
        with learning.connection(learning.config_for(self.project, hermes_home=first)) as db:
            db.execute('DELETE FROM messages')
        learning.import_hermes(self.project, first, completed_session='s', automatic=True)
        self.assertEqual(self.report()['attempts'], 0)
        self.turn('same', harness='hermes', profile=second, loaded=self.loaded[:1])
        learning.import_hermes(self.project, second, completed_session='s', automatic=True)
        with learning.connection(self.config) as db:
            current = db.execute('SELECT user_seq,answer_seq FROM outcome_attempts').fetchone()
            self.assertTrue(set(current).isdisjoint(prior))
            db.execute('DELETE FROM messages WHERE seq IN (?,?)', tuple(prior))
        learning.import_hermes(self.project, second, completed_session='s', automatic=True)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_attempts').fetchone()[0], 1)
            db.execute('DELETE FROM messages')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_mirror_messages').fetchone()[0], 0)

    def test_excluded_opencode_turn_cannot_return_without_read_metadata(self):
        from scripts.learning_defaults import PREFERENCES

        write_json(self.home / PREFERENCES, {'exclude': ['one']})
        self.turn('previous', harness='opencode')
        for role in ('assistant', 'abandoned'):
            key = dict(project=str(self.project), session='s', harness='opencode', turn='omit-' + role,
                       role='user', text='Private prompt.', loaded=[])
            self.assertEqual(self.cli('observe', payload=key)['status'], 'inserted')
            rejected = {'inserted': False, 'status': 'rejected', 'reason': 'excluded'}
            final = {**key, 'role': role, 'capture_facts': {'journal': {'reads': [dict(self.loaded[0], id='a')]}}}
            self.assertEqual(self.cli('observe', payload=final), rejected)
            for replay in ('user', role, 'assistant'):
                self.assertEqual(self.cli('observe', payload={**key, 'role': replay}), rejected)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_attempts').fetchone()[0], 1)
            markers = [row[0] for row in db.execute('SELECT witness FROM opencode_exclusions')]
            self.assertEqual(len(set(markers)), 2)
            for marker in markers:
                self.assertRegex(marker, '^[a-f0-9]{64}$')
        self.assertEqual(self.cli('observe', payload=dict(project=str(self.project), opencode_cursor='s')),
                         {'status': 'ok', 'cursor': 'previous', 'pending': None})
        self.turn('omit-assistant', session='unrelated', harness='opencode')

    def test_receipt_distinguishes_replay_denial_and_abandonment(self):
        message = dict(project=str(self.project), session='s', harness='opencode', turn='a', role='user',
                       text='An example.', loaded=[])
        cursor = dict(project=str(self.project), opencode_cursor='s')
        self.assertEqual(self.cli('observe', payload=message)['status'], 'inserted')
        self.assertEqual(self.cli('observe', payload=message)['status'], 'duplicate')
        self.assertEqual(self.cli('observe', payload=cursor)['pending'], 'a')
        self.assertEqual(self.cli('observe', payload={**message, 'role': 'abandoned'})['status'], 'abandoned')
        self.assertEqual(self.cli('observe', payload=cursor),
                         {'status': 'ok', 'cursor': 'a', 'pending': None, 'cursor_abandoned': True})
        self.assertEqual(self.report()['abandoned_turns'], 1)
        self.assertEqual(self.report()['completed_turns'], 0)
        self.policy['automation']['permissions']['capture'] = False
        self.enable()
        self.assertEqual(self.cli('observe', payload=message)['status'], 'rejected')
        self.assertEqual(self.cli('observe', payload=cursor)['status'], 'rejected')
        self.assertEqual(self.report()['status'], 'disabled')

    def test_derived_rows_expire_with_source_and_do_not_contain_free_text(self):
        marker = 'private-unique-value'
        self.turn('a', session=marker, prompt=marker, loaded=self.loaded[:1],
                  events=[{'id': marker, 'tool': 'read', 'status': 'ok', 'result_sample': marker}],
                  facts={'task_id': marker, 'client': marker, 'usage': {'input_tokens': 0, 'output_tokens': -1}})
        with learning.connection(self.config) as db:
            row = db.execute('SELECT * FROM outcome_attempts').fetchone()
            self.assertEqual((row['input_tokens'], row['output_tokens'], row['cache_read_tokens']), (0, None, None))
            tables = ('outcome_tasks', 'outcome_attempts', 'outcome_events', 'outcome_reads')
            for table in tables:
                values = str([tuple(row) for row in db.execute('SELECT * FROM ' + table)])
                for raw in (marker, str(self.home), 'A possible answer.'):
                    self.assertNotIn(raw, values)
            db.execute("DELETE FROM messages WHERE role='user'")
            for table in tables:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0], 0, table)

    def test_existing_database_is_rehearsed_once_and_rollback_preserves_legacy_rows(self):
        from scripts import learning_journal_schema as schema
        from scripts.learning_outcomes import status
        from scripts.learning_observations import SCHEMA

        # Use the old tables with the exact current enrollment.
        # enable also initializes an empty current-version journal.
        if self.path.is_file():
            self.path.rename(self.path.with_suffix('.fresh'))
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(learning.SCHEMA + SCHEMA)
            db.executemany("INSERT INTO messages(harness,session,turn,role,bindings) "
                           "VALUES('codex','old','1',?,?)",
                           [('user', '{}'), ('assistant', json.dumps({'one': 'a' * 64}))])
            db.commit()
            original = db.execute('SELECT * FROM messages').fetchall()
        with patch.object(schema, '_rehearse', side_effect=sqlite3.DatabaseError('backup unavailable')):
            with self.assertRaisesRegex(sqlite3.DatabaseError, 'backup unavailable'):
                with learning.connection(self.config):
                    self.fail('Capture must not run after an unsuccessful migration')
        with closing(sqlite3.connect(self.path)) as db:
            self.assertFalse(schema.installed(db))
            self.assertEqual(original, db.execute('SELECT * FROM messages').fetchall())
        with patch.object(schema, '_rehearse', wraps=schema._rehearse) as backup:
            for _ in range(2):
                with learning.connection(self.config) as db:
                    self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM messages')], original)
                    self.assertEqual(status(db, self.config)['versions'][0]['version'], 'a' * 64)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_reads').fetchone()[0], 0)
                    self.assertEqual(tuple(db.execute('SELECT version,migrated_messages FROM outcome_schema').fetchone()),
                                     (1, 2))
            backup.assert_called_once()

    def test_failure_after_message_insert_rolls_back_the_whole_completion(self):
        from scripts import learning_journal

        self.assertTrue(learning.observe(self.project, 'codex', 's', 'a', 'user', 'Check.', []))
        with patch.object(learning_journal, '_actions', side_effect=RuntimeError('interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                learning.observe(self.project, 'codex', 's', 'a', 'assistant', 'A reply.', self.loaded,
                                 tool_events=[{'id': 'a', 'tool': 'read', 'status': 'ok'}])
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 1)
            for name in ('outcome_attempts', 'outcome_tasks', 'outcome_reads', 'outcome_events', 'observations'):
                self.assertEqual(db.execute('SELECT COUNT(*) FROM ' + name).fetchone()[0], 0, name)

    def test_excluded_stale_read_is_removed_and_cannot_wake_or_advance_outcomes(self):
        from scripts.learning_defaults import PREFERENCES

        write_json(self.home / PREFERENCES, {'exclude': ['one']})
        old = self.loaded[0]
        self.assertTrue(learning.observe(self.project, 'codex', 's', 'a', 'user', 'Check.', []))
        Path(old['path']).write_text(Path(old['path']).read_text() + 'New instruction.\n')
        self.assertFalse(learning.observe(self.project, 'codex', 's', 'a', 'assistant', 'An answer.', [],
                                          capture_facts={'journal': {'reads': [dict(old, id='read')]}}))
        with learning.connection(self.config) as db:
            self.assertFalse(db.execute('SELECT 1 FROM messages').fetchone())
            self.assertFalse(db.execute('SELECT 1 FROM outcome_attempts').fetchone())
        self.wake.assert_not_called()

    def test_desktop_recovery_is_once_and_text_only(self):
        from scripts.learning_desktop import _insert_pair

        with learning.connection(self.config) as db:
            for first in (True, False, False):
                self.assertEqual(_insert_pair(db, self.config, 's', 'r', 'Hello', 'Hi', allow_partial=True), first)
            self.assertEqual(tuple(db.execute('SELECT client,origin,tool_calls FROM outcome_attempts').fetchone()),
                             ('codex_desktop', 'desktop_text', None))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_reads').fetchone()[0], 0)
        self.assertEqual(self.report()['reasons'], {'text_only': 1})

    def test_direct_receipt_preserves_the_recovered_codex_client(self):
        from scripts.learning_desktop import _insert_pair

        with learning.connection(self.config) as db:
            for turn in ('legacy', 'cli'):
                self.assertTrue(_insert_pair(db, self.config, 's', turn, 'Hello', 'Hi', allow_partial=True,
                                             cli=turn == 'cli'))
            self.assertFalse(_insert_pair(db, self.config, 's', 'legacy', 'Hello', 'Hi', allow_partial=True,
                                          cli=True))
        for turn, client, applications in [('legacy', 'codex_cli', 0), ('cli', 'codex_desktop', 0),
                                            ('cli', None, 0), ('cli', 'codex', 0),
                                            ('cli', 'codex_cli', 2), ('cli', 'codex_cli', 2),
                                            ('legacy', 'codex', 4)]:
            self.assertFalse(learning.observe(self.project, 'codex', 's', turn, 'assistant', 'Hi', self.loaded,
                                              capture_facts={'journal': {'client': client}} if client else None))
            self.assertEqual(self.report()['applications'], applications)
        with learning.connection(self.config) as db:
            rows = db.execute('SELECT client,origin FROM outcome_attempts')
            self.assertEqual(dict(rows), {'codex_desktop': 'desktop_enriched', 'codex_cli': 'cli_enriched'})
            self.assertFalse(db.execute("SELECT 1 FROM outcome_events WHERE kind='verdict'").fetchone())
        self.assertEqual(self.report()['attributed_tasks'], 0)

    def test_delivery_skips_are_explicit_and_untrusted_tools_cannot_claim_success(self):
        self.turn('mixed', loaded=self.loaded[:1],
                  events=[{'id': 'call', 'tool': 'read', 'status': 'ok'},
                          {'id': 'call', 'tool': 'read', 'status': 'error'},
                          {'id': None, 'tool': 'read', 'status': 'error'},
                          {'id': 'retry', 'tool': 'read', 'status': 'ok', 'retry_of': 'call'}])
        report = self.report()
        self.assertEqual((report['unknown_outcomes'], report['delivery_errors']), (1, 2))
        self.assertEqual(report['reasons']['invalid_or_conflicting_event'], 2)
        self.assertEqual(report['tool_calls'], 1)
        self.assertEqual(report['tool_retries'], 1)

    def test_competing_snapshots_cannot_bind_by_list_order(self):
        first = self.loaded[0]
        path = Path(first['path'])
        path.write_text(path.read_text() + 'Revised.\n')
        second = next(item for item in learning.source_inventory(self.config) if item['path'] == first['path'])
        for idx, order in enumerate(([first, second], [second, first])):
            self.assertEqual(learning.binding(self.config, order), {})
            self.turn(str(idx), loaded=order, facts={'reads': [dict(item, id=str(j)) for j, item in enumerate(order)]})
        self.assertEqual(self.report()['applications'], 4)
        self.assertEqual(self.report()['ambiguous_tasks'], 2)
        self.assertEqual(self.report()['attributed_tasks'], 0)

    def test_recovered_answer_needs_a_complete_match_before_direct_evidence(self):
        from scripts.learning_desktop import _insert_pair
        from scripts.learning_observations import LEGACY_EXCERPT_LIMIT

        preview = 'Я' * LEGACY_EXCERPT_LIMIT
        cases = [
            (preview[:-1], preview[:-1], True),
            (preview, preview, True),
            (preview + 'a', preview + 'a', True),
            (preview + 'a', preview, False),
            (preview + 'a', preview + 'b', False),
            ('password=example', '[redacted]', False),
            (preview + ' password=example', preview + ' [redacted]', False),
            ('sshpass -P Label example', 'sshpass -P [prompt] example', False),
            ('Use [prompt] here.', 'Use [prompt] here.', True),
        ]
        for client in ('codex_cli', 'codex_desktop'):
            for index, (original, received, match) in enumerate(cases):
                with self.subTest(client=client, case=index):
                    turn = f'{client}-{index}'
                    with learning.connection(self.config) as db:
                        self.assertTrue(_insert_pair(db, self.config, 's', turn, 'Hello', original,
                                                     allow_partial=True, cli=client == 'codex_cli'))
                    for _ in range(2):
                        self.assertFalse(learning.observe(
                            self.project, 'codex', 's', turn, 'assistant', received, self.loaded,
                            tool_events=[{'tool': 'read', 'status': 'ok', 'id': 'r1'}],
                            capture_facts={'journal': {'client': client}}))
                    with learning.connection(self.config) as db:
                        row = db.execute("""
                            SELECT (SELECT COUNT(*) FROM outcome_reads WHERE attempt=a.id),
                                   (SELECT COUNT(*) FROM outcome_events WHERE attempt=a.id AND kind='action'),
                                   (SELECT COUNT(*) FROM outcome_events WHERE attempt=a.id AND kind='verdict')
                            FROM outcome_attempts a JOIN messages m ON m.seq=a.answer_seq WHERE m.turn=?
                        """, (turn,)).fetchone()
                        self.assertEqual(tuple(row), (2, 1, 0) if match else (0, 0, 0))
        self.wake.assert_not_called()

    def test_unavailable_task_answer_never_uses_the_preview_as_proof(self):
        from scripts import learning_journal
        from scripts.learning_desktop import _insert_pair
        from scripts.learning_observations import LEGACY_EXCERPT_LIMIT

        preview = 'A' * LEGACY_EXCERPT_LIMIT
        with learning.connection(self.config) as db:
            self.assertTrue(_insert_pair(db, self.config, 's', 'r', 'Hello', preview, allow_partial=True))

            def replay(config, client='codex_desktop'):
                facts = {'journal': {'client': client}} if client else {}
                learning_journal.duplicate(db, config, ('codex', 's', 'r'), preview, self.loaded, {}, facts, [])
                self.assertFalse(db.execute('SELECT 1 FROM outcome_reads').fetchone())

            replay(self.config, None)
            replay(self.config, 'codex')
            replay(dict(self.config, automation=dict(self.config['automation'], reflect=False)))
            self.assertEqual(db.execute('UPDATE task_answers SET complete=0').rowcount, 1)
            replay(self.config)
            db.execute('DELETE FROM task_answers')
            replay(self.config)
            db.execute('ALTER TABLE task_answers RENAME TO older_answers')
            replay(self.config)

    def test_recovered_desktop_can_add_direct_proof_once_and_never_resurrect_cancelled_turns(self):
        from scripts.learning_desktop import _insert_pair

        with learning.connection(self.config) as db:
            self.assertTrue(_insert_pair(db, self.config, 's', 'r', 'Hello', 'Hi', allow_partial=True))
        for answer in ('A different answer', 'Hi', 'Hi'):
            self.assertFalse(learning.observe(self.project, 'codex', 's', 'r', 'assistant', answer, self.loaded,
                                              tool_events=[{'tool': 'read', 'status': 'ok', 'id': 'r1'}]))
            self.assertEqual(self.report()['applications'], 2 if answer == 'Hi' else 0)
        self.assertTrue(learning.observe(self.project, 'codex', 's', 'c', 'user', 'Hello', []))
        self.assertFalse(learning.observe(self.project, 'codex', 's', 'c', 'abandoned', '', []))
        with learning.connection(self.config) as db:
            self.assertFalse(_insert_pair(db, self.config, 's', 'c', 'Hello', 'Hi', allow_partial=True))
        self.assertFalse(learning.observe(self.project, 'codex', 's', 'c', 'assistant', 'Hi', self.loaded))
        self.assertEqual(self.report()['tool_calls'], 1)
        self.assertEqual(self.report()['abandoned_turns'], 1)
        self.assertEqual(self.report()['completed_turns'], 1)
        with learning.connection(self.config) as db:
            self.assertFalse(db.execute("SELECT 1 FROM messages WHERE role='assistant' AND bindings!='{}'").fetchone())
            self.assertFalse(db.execute('SELECT 1 FROM evidence').fetchone())

    def test_skill_read_alone_never_confirms_an_instruction(self):
        self.turn('only', loaded=self.loaded[:1])
        self.assertEqual(self.report()['instructions'], {'inferred': 0, 'confirmed': None})
        self.assertIsNone(self.report()['tool_calls'])
        self.assertEqual(self.report()['versions'][0]['unknown'], 1)
        self.assertEqual(self.report()['versions'][0]['measured'], 0)
        self.assertEqual(self.report()['versions'][0]['version'], self.loaded[0]['snapshot_hash'])

    def test_partial_turn_before_a_new_completion_stays_recoverable(self):
        for turn in ('a', 'b', 'c'):
            self.assertTrue(learning.observe(self.project, 'opencode', 's', turn, 'user', 'Example', []))
        self.assertTrue(learning.observe(self.project, 'opencode', 's', 'c', 'assistant', 'Ok.', []))
        cursor = dict(project=str(self.project), opencode_cursor='s')
        receipt = self.cli('observe', payload=cursor)
        self.assertEqual(receipt['cursor'], 'c')
        self.assertEqual(receipt['pending_turns'], ['a', 'b'])
        message = dict(project=str(self.project), session='s', harness='opencode', turn='missing', role='abandoned',
                       text='', loaded=[])
        self.assertEqual(self.cli('observe', payload=message)['status'], 'rejected')
        self.assertEqual(self.cli('observe', payload={**message, 'turn': 'b'})['status'], 'abandoned')
        self.assertEqual(self.cli('observe', payload=cursor)['pending'], 'a')
        self.assertTrue(learning.observe(self.project, 'opencode', 's', 'a', 'assistant', 'Ok.', []))
        self.assertEqual(self.cli('observe', payload=cursor), {'status': 'ok', 'cursor': 'c', 'pending': None})

    def test_old_automatic_pointer_is_not_a_late_explicit_target(self):
        self.turn('work', loaded=self.loaded[:1])
        self.turn('middle')
        self.assertTrue(learning.observe(self.project, 'codex', 's', 'reply', 'user', 'I verified it works.', [],
                                         target_turn='work', capture_facts={'journal': {'adjacent_only': True}}))
        self.assertTrue(learning.observe(self.project, 'codex', 's', 'reply', 'assistant', 'Thanks.', []))
        self.assertEqual(self.report()['attributed_tasks'], 0)
        self.turn('late', prompt='I verified it works.', target='work')
        self.assertEqual(self.report()['attributed_tasks'], 1)

    def test_conflicting_read_never_awards_credit_to_the_last_live_tree(self):
        entry = self.loaded[0]
        self.turn('work', loaded=[entry], facts={'reads': [
            dict(entry, id='old', snapshot_hash='f' * 64), dict(entry, id='current')]})
        self.turn('ok', prompt='I verified it works.', target='work')
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT bindings FROM messages WHERE turn='work' AND role='assistant'").fetchone()[0],
                             '{}')
            self.assertFalse(db.execute('SELECT 1 FROM evidence').fetchone())
        self.assertEqual(self.report()['ambiguous_tasks'], 1)
        self.assertEqual(self.report()['attributed_tasks'], 0)

    def test_unknown_journal_version_is_preserved_and_opt_out_suppresses_writes(self):
        self.turn('work', loaded=self.loaded[:1])
        self.policy['automation']['continuous_learning']['track_reuse_after_patch'] = False
        self.enable()
        self.turn('other')
        self.assertEqual(self.report(), {'status': 'disabled', 'reason': 'tracking_disabled'})
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_attempts').fetchone()[0], 1)
            db.execute('UPDATE outcome_schema SET version=999')
            db.commit()
        self.policy['automation']['continuous_learning']['track_reuse_after_patch'] = True
        write_json(self.project / learning.CONFIG, self.policy)
        from scripts.learning_journal_schema import ensure

        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaisesRegex(sqlite3.DatabaseError, 'Unsupported'):
                ensure(db, {**self.config, 'automation': self.policy['automation']})
            self.assertEqual(db.execute('SELECT version FROM outcome_schema').fetchone()[0], 999)

    def test_explicit_correction_prevents_positive_first_pass_in_both_reports(self):
        from scripts.learning_outcomes import status

        self.turn('work', loaded=self.loaded[:1])
        self.turn('ok', prompt='I verified it works.', target='work')
        self.turn('middle')
        self.turn('fix', prompt='Fix the missed case.', loaded=self.loaded[:1], target='work')
        self.turn('confirmed', prompt='I verified it works.', target='fix')
        self.assertEqual(self.report()['versions'][0]['first_pass'], 0)
        with learning.connection(self.config) as db:
            stats = status(db, self.config)['versions'][0]
            self.assertEqual((stats['measured_tasks'], stats['corrections'], stats['first_pass']), (1, 1, 0))

    def feedback_profile(self, name, note, *, session='same'):
        profile = self.profile(name)
        self.turn('task', loaded=self.loaded[:1], harness='hermes', profile=profile, session=session)
        self.turn('reply', prompt=note, target='task', harness='hermes', profile=profile, session=session)
        return profile

    def imported_corrections(self):
        with learning.connection(self.config) as db:
            receipts = list(db.execute("SELECT * FROM evidence WHERE origin='session' AND kind='correction' ORDER BY id"))
            observations = list(db.execute("SELECT * FROM observations WHERE kind='correction' ORDER BY id"))
        return receipts, observations

    def test_permitted_automatic_replay_links_the_exact_manual_observation_once(self):
        profile = self.feedback_profile('first', 'Correction: Always include the team.')
        learning.import_hermes(self.project, profile)
        before, = self.imported_corrections()[1]
        self.assertNotIn('hermes_attempt', json.loads(before['details']))
        for _ in range(2):
            result = learning.import_hermes(self.project, profile, completed_session='same', automatic=True)
            self.assertEqual((result['imported'], result['observations']), (0, 0))
            after, = self.imported_corrections()[1]
            detail = json.loads(after['details'])
            self.assertIn('hermes_attempt', detail)
            with learning.connection(self.config) as db:
                attempt, = db.execute("SELECT DISTINCT attempt FROM outcome_reads WHERE skill='one'").fetchall()
            self.assertEqual(detail.pop('hermes_attempt'), attempt[0])
            self.assertEqual(detail, json.loads(before['details']))
            self.assertEqual((after['id'], after['witness']), (before['id'], before['witness']))

    def test_automatic_replay_does_not_link_a_different_manual_observation(self):
        profile = self.feedback_profile('first', 'Correction: Always include the team.')
        learning.import_hermes(self.project, profile)
        with learning.connection(self.config) as db:
            db.execute("UPDATE observations SET details=json_set(details,'$.prompt','Another report')")
        learning.import_hermes(self.project, profile, completed_session='same', automatic=True)
        row, = self.imported_corrections()[1]
        self.assertNotIn('hermes_attempt', json.loads(row['details']))
        self.assertEqual(json.loads(row['details'])['prompt'], 'Another report')

    def test_import_retains_two_different_corrections_for_one_native_key(self):
        from scripts.learning_observations import evidence_witnesses

        notes = ['Correction: Keep the owner. [skillcraft-case:status]',
                 'Correction: Keep the deadline. [skillcraft-case:status]']
        profiles = [self.feedback_profile(f'profile-{i}', note) for i, note in enumerate(notes)]
        profiles.append(self.feedback_profile('same-exchange', notes[0]))
        before = [(learning.config_for(self.project, hermes_home=p)['state'] / 'journal.sqlite').read_bytes()
                  for p in profiles]
        for profile in reversed(profiles):
            learning.import_hermes(self.project, profile)
        for profile in profiles:
            result = learning.import_hermes(self.project, profile)
            self.assertEqual((result['imported'], result['duplicates'], result['observations']), (0, 1, 0))
        receipts, observations = self.imported_corrections()
        self.assertCountEqual([row['note'] for row in receipts], notes)
        self.assertCountEqual([row['excerpt'] for row in observations], notes)
        for receipt, row in zip(receipts, observations):
            self.assertIn(('session', receipt['witness']), list(evidence_witnesses(row)))
            self.assertEqual(receipt['note'], row['excerpt'])
            self.assertNotIn(row['excerpt'], row['witness'])
            self.assertFalse(receipt['reproducible'])
        for profile, original in zip(profiles, before):
            journal = learning.config_for(self.project, hermes_home=profile)['state'] / 'journal.sqlite'
            self.assertEqual(journal.read_bytes(), original)

    def test_hermes_consumption_resumes_at_the_other_profiles_correction(self):
        from scripts import learning_periodic as periodic

        version = self.loaded[0]['snapshot_hash']
        first, second = ('Correction: Keep the owner. [skillcraft-case:status]',
                         'Correction: Keep the date. [skillcraft-case:status]')
        for name, note in [('one', first), ('two', second)]:
            profile = self.feedback_profile(name, note)
            learning.import_hermes(self.project, profile, completed_session='same', automatic=True)
            learning.import_hermes(self.project, profile, completed_session='same', automatic=True)
        with learning.connection(self.config) as db:
            periodic._ensure_review_state(db)
            rows = periodic._evidence(db, self.config, 'one', version)
            self.assertEqual([r['note'] for r in rows], [first, second])
            plan = {'name': 'one', 'latest': {'after_hash': version}}
            periodic._finish_training(db, plan, {'status': rows[1]})
            used = [(r['note'], r['consumed']) for r in db.execute("SELECT * FROM evidence ORDER BY id")]
            self.assertEqual(used, [(first, 0), (second, 1)])
            self.assertEqual(periodic._evidence(db, self.config, 'one', version), rows[:1])
            periodic._finish_training(db, plan, {'status': rows[0]})
            self.assertEqual(periodic._evidence(db, self.config, 'one', version), [])

    def test_hermes_matching_uses_the_retained_note_beyond_the_short_preview(self):
        from scripts import learning_periodic as periodic

        version = self.loaded[0]['snapshot_hash']
        prefix = 'Correction: [skillcraft-case:status] ' + ('Column. ' * 87)
        for name in ('first', 'second'):
            profile = self.feedback_profile(name, prefix + name)
            learning.import_hermes(self.project, profile)
        receipts, observations = self.imported_corrections()
        self.assertEqual((len(receipts), len(observations)), (2, 2))
        self.assertEqual(observations[0]['excerpt'][:700], observations[1]['excerpt'][:700])
        with learning.connection(self.config) as db:
            periodic._ensure_review_state(db)
            db.execute("UPDATE evidence SET consumed=1 WHERE id=?", (receipts[0]['id'],))
            remaining = periodic._evidence(db, self.config, 'one', version)
            self.assertEqual([r['id'] for r in remaining], [f"observation:{observations[1]['id']}"])

    def test_legacy_hermes_receipts_keep_their_ids_and_usage_when_another_profile_arrives(self):
        first = self.feedback_profile('original', 'Correction: Keep the owner. [skillcraft-case:status]')
        second = self.feedback_profile('alternative', 'Correction: Keep the date. [skillcraft-case:status]')
        learning.import_hermes(self.project, first)
        old = ['hermes', 'same', 'reply', 'task', 'one', 'correction']
        legacy = 'hermes-import:' + learning.hermes_feedback_identity(old)
        with learning.connection(self.config) as db:
            db.execute("UPDATE evidence SET consumed=1, witness=? WHERE origin='session'", (legacy,))
            db.execute("UPDATE observations SET witness=? WHERE kind='correction'",
                       (json.dumps(['hermes', 'same', 'task', 'reply', 'correction']),))
        old_receipts, old_observations = self.imported_corrections()
        for profile in (second, first, first, second):
            learning.import_hermes(self.project, profile)
        receipts, observations = self.imported_corrections()
        self.assertEqual(receipts[:1], old_receipts)
        self.assertEqual(observations[:1], old_observations)
        self.assertEqual([r['consumed'] for r in receipts], [1, 0])
        self.assertEqual(len(observations), 2)

    def test_import_queues_distinct_unbound_hermes_literals_once(self):
        from scripts import learning_reflection as reflection

        for name, value in [('first', 'FLAG'), ('second', 'flag'), ('replay', 'FLAG')]:
            profile = self.profile(name)
            self.turn('task', harness='hermes', profile=profile, session='same')
            self.turn('reply', prompt=f'Correction: Always use the literal {value}.', target='task',
                      harness='hermes', profile=profile, session='same')
            learning.import_hermes(self.project, profile, completed_session='same', automatic=True)
        receipts, observations = self.imported_corrections()
        self.assertEqual((len(receipts), len(observations)), (0, 2))
        with learning.connection(self.config) as db:
            queued = [json.loads(row[0]) for row in db.execute('SELECT row_ids FROM after_turn_queue ORDER BY id')]
        self.assertEqual(queued, [[row['id']] for row in observations])
        self.assertEqual(len({reflection._key(row) for row in observations}), 2)

    def test_hermes_learning_keeps_distinct_approved_notes_and_checks_the_retained_tail(self):
        from scripts import learning_periodic as periodic, learning_reflection as reflection

        version = self.loaded[0]['snapshot_hash']
        prefix = 'Correction: Always keep both columns. [skillcraft-case:status] ' + ('Column. ' * 87)
        protected = 'Write a summary of the important regional traffic statistics for the month of May.'
        notes = [prefix + 'Always use the literal FLAG.', prefix + 'Always use the literal flag.', prefix + protected]
        for i, note in enumerate(notes):
            learning.import_hermes(self.project, self.feedback_profile(f'profile-{i}', note))
        receipts, observations = self.imported_corrections()
        self.assertEqual([r['note'] for r in receipts], notes)
        holdout = [{'id': 'protected', 'prompt': protected, 'expectations': ['Include a chart.']}]
        with learning.connection(self.config) as db, patch.object(periodic, '_holdout_cases', return_value=holdout):
            rows = reflection._without_holdout(db, observations, holdout)
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(reflection.early_evidence(row) for row in rows))
            self.assertEqual([reflection.early_evidence(row)['feedback'] for row in rows], notes[:2])
            self.assertEqual(len({reflection._key(row) for row in rows}), 2)
            periodic._ensure_review_state(db)
            evidence = periodic._evidence(db, self.config, 'one', version)
            self.assertEqual([row['note'] for row in evidence], notes[:2])
            periodic._finish_training(db, {'name': 'one', 'latest': {'after_hash': version}}, {'status': evidence[1]})
            self.assertEqual(periodic._evidence(db, self.config, 'one', version), evidence[:1])

    def test_hermes_replay_confirms_consumed_legacy_receipt_with_matching_full_note(self):
        from scripts import learning_periodic as periodic, learning_reflection as reflection

        version = self.loaded[0]['snapshot_hash']
        prefix = 'Correction: [skillcraft-case:status] ' + ('Column. ' * 87)
        protected = 'Write a summary of the important regional traffic statistics for the month of May.'
        original = self.feedback_profile('long', prefix + protected)
        other = self.feedback_profile('other', prefix + 'second')
        learning.import_hermes(self.project, original)
        legacy = learning.hermes_feedback_identity(['hermes', 'same', 'reply', 'task', 'one', 'correction'])
        with learning.connection(self.config) as db:
            periodic._ensure_review_state(db)
            db.execute("UPDATE evidence SET consumed=1, witness=? WHERE origin='session'", ('hermes-import:' + legacy,))
            db.execute("UPDATE observations SET witness=?, excerpt=?, details=? WHERE kind='correction'",
                       (json.dumps(['hermes', 'same', 'task', 'reply', 'correction']), prefix[:700],
                        json.dumps({'prompt': 'Check a sample.', 'answer': 'Done.', 'review_turn': 'reply'})))
            self.assertEqual(len(periodic._evidence(db, self.config, 'one', version)), 1)
        for profile in (other, original, original, other):
            learning.import_hermes(self.project, profile)
        receipts, observations = self.imported_corrections()
        self.assertEqual([r['consumed'] for r in receipts], [1, 0])
        self.assertEqual(len(observations), 2)
        with learning.connection(self.config) as db:
            remaining = periodic._evidence(db, self.config, 'one', version)
            holdout = [{'id': 'protected', 'prompt': protected, 'expectations': ['Include a chart.']}]
            approved = reflection._without_holdout(db, observations, holdout)
            self.assertEqual([r['excerpt'] for r in approved], [prefix + 'second'])
        self.assertEqual([r['id'] for r in remaining], [f"observation:{observations[1]['id']}"])

    def test_hermes_reproduced_correction_keeps_the_same_training_note_on_both_paths(self):
        from scripts import learning_periodic as periodic

        version = self.loaded[0]['snapshot_hash']
        note = 'Correction: Always keep both columns. [skillcraft-case:status] ' + ('Column. ' * 87) + 'Use FLAG.'
        with learning.connection(self.config) as db:
            learning.record(db, 'prior', 'one', version, 'ab', 'codex', 's', 'task', 'family', 'status',
                            'failure', 'Wrong case.', True)
            db.execute("UPDATE evidence SET consumed=1")
        learning.import_hermes(self.project, self.feedback_profile('long', note))
        with learning.connection(self.config) as db:
            rows = periodic._evidence(db, self.config, 'one', version)
        self.assertEqual([r['id'].split(':')[0] for r in rows], ['observation', 'evidence'])
        self.assertEqual([r['note'] for r in rows], [note, note])

    def test_returning_to_the_approved_version_checks_the_newly_available_tail(self):
        from scripts import learning_periodic as periodic, learning_reflection as reflection

        protected = 'Write a summary of the important regional traffic statistics for the month of May.'
        note = 'Correction: Always keep both columns. [skillcraft-case:status] ' + ('Column. ' * 87) + protected
        profile = self.feedback_profile('long', note)
        source = Path(self.loaded[0]['path'])
        original = source.read_text()
        source.write_text(original + 'Change.\n')
        self.assertEqual(learning.import_hermes(self.project, profile)['skipped'], 1)
        source.write_text(original)
        self.assertEqual(learning.import_hermes(self.project, profile)['imported'], 1)
        receipts, observations = self.imported_corrections()
        self.assertEqual((len(receipts), len(observations)), (1, 1))
        holdout = [{'id': 'protected', 'prompt': protected, 'expectations': ['Include a chart.']}]
        with learning.connection(self.config) as db, patch.object(periodic, '_holdout_cases', return_value=holdout):
            self.assertEqual(reflection._without_holdout(db, observations, holdout), [])
            self.assertEqual(periodic._evidence(db, self.config, 'one', self.loaded[0]['snapshot_hash']), [])

    def test_late_hermes_receipt_distinguishes_different_tails(self):
        self.check_late_hermes_receipt('second')

    def test_late_hermes_receipt_does_not_duplicate_a_confirmed_copy(self):
        self.check_late_hermes_receipt('first')

    def check_late_hermes_receipt(self, other):
        from scripts import learning_periodic as periodic, learning_reflection as reflection

        version = self.loaded[0]['snapshot_hash']
        prefix = 'Correction: Always keep both columns. [skillcraft-case:status] ' + ('Column. ' * 87)
        first = self.feedback_profile('late', prefix + 'first')
        second = self.feedback_profile('another', prefix + other)
        expected = list(dict.fromkeys([prefix + other, prefix + 'first']))
        config = learning.config_for(self.project, hermes_home=first)
        with learning.connection(config) as db:
            row = db.execute("SELECT * FROM evidence WHERE origin='session'").fetchone()
            db.execute("DELETE FROM evidence WHERE id=?", (row['id'],))
        partial = learning.import_hermes(self.project, first, completed_session='same', automatic=True)
        self.assertEqual(partial['observations'], 0)
        learning.import_hermes(self.project, second, completed_session='same', automatic=True)
        with learning.connection(config) as db:
            learning.record(db, *(row[f] for f in ('witness', 'skill', 'version', 'origin', 'harness', 'session',
                                                  'turn', 'independent', 'case_id', 'kind', 'note')))
        for profile in (first, second, first, second):
            learning.import_hermes(self.project, profile, completed_session='same', automatic=True)
        receipts, observations = self.imported_corrections()
        self.assertEqual([r['note'] for r in receipts], expected)
        self.assertEqual([len(r['excerpt']) for r in observations], [700] * len(expected))
        with learning.connection(self.config) as db:
            periodic._ensure_review_state(db)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0], len(expected))
            approved = reflection._without_holdout(db, observations, [])
            self.assertEqual([reflection.early_evidence(r)['feedback'] for r in approved], expected)
            self.assertEqual(len({reflection._key(r) for r in approved}), len(expected))
            evidence = periodic._evidence(db, self.config, 'one', version)
            self.assertEqual([item['note'] for item in evidence], expected)
            periodic._finish_training(db, {'name': 'one', 'latest': {'after_hash': version}}, {'status': evidence[0]})
            used = [(r['note'], r['consumed']) for r in db.execute("SELECT * FROM evidence ORDER BY id")]
            self.assertEqual(used, [(text, int(i == 0)) for i, text in enumerate(expected)])

    def test_import_queues_distinct_case_sensitive_hermes_literals_once(self):
        for name, value in [('first', 'FLAG'), ('second', 'flag'), ('replay', 'FLAG')]:
            profile = self.feedback_profile(name, f'Correction: Always use the literal {value}. [skillcraft-case:status]')
            for _ in range(2):
                learning.import_hermes(self.project, profile, completed_session='same', automatic=True)
        receipts, observations = self.imported_corrections()
        self.assertEqual(len(receipts), 2)
        with learning.connection(self.config) as db:
            queued = [json.loads(row[0]) for row in db.execute('SELECT row_ids FROM after_turn_queue ORDER BY id')]
        self.assertEqual(queued, [[row['id']] for row in observations])
        self.assertEqual(len(queued), 2)

    def test_hermes_import_does_not_replace_a_protected_case_with_its_training_peer(self):
        from scripts import learning_periodic as periodic

        version = self.loaded[0]['snapshot_hash']
        train = 'Correction: Always keep the column name. [skillcraft-case:train]'
        withheld = 'Correction: Keep the gray legend. [skillcraft-case:withheld]'
        for name, note in [('one', withheld), ('two', train)]:
            learning.import_hermes(self.project, self.feedback_profile(name, note))
        holdout = [{'id': 'withheld', 'prompt': 'Build a chart for the towers.', 'expectations': ['Include a legend.']}]
        with learning.connection(self.config) as db, patch.object(periodic, '_holdout_cases', return_value=holdout):
            rows = periodic._evidence(db, self.config, 'one', version)
            self.assertEqual([r['note'] for r in rows], [train])
        receipts, observations = self.imported_corrections()
        self.assertEqual((len(receipts), len(observations)), (2, 2))

    def test_hermes_import_keeps_the_same_correction_on_a_new_version(self):
        note = 'Correction: Always keep the column name. [skillcraft-case:train]'
        learning.import_hermes(self.project, self.feedback_profile('first', note))
        prior = self.loaded[0]['snapshot_hash']
        source = Path(self.loaded[0]['path'])
        source.write_text(source.read_text() + 'Revised.\n')
        self.loaded = sorted(learning.source_inventory(self.config), key=lambda item: item['path'])
        learning.import_hermes(self.project, self.feedback_profile('second', note))
        receipts, observations = self.imported_corrections()
        for rows in receipts, observations:
            self.assertEqual([r['version'] for r in rows], [prior, self.loaded[0]['snapshot_hash']])

    def checked_profile_turn(self, profile, session, value, *, task=False, alias=None, case='rows', failed=False):
        from scripts import learning_journal as journal
        from scripts.learning_observations import write_observation

        key = ('hermes', session, 'work')
        self.turn('work', session=session, profile=profile, harness='hermes', loaded=self.loaded[:1],
                  facts={'client': 'hermes', 'usage': {'input_tokens': 10, 'output_tokens': 3}})
        source = learning.config_for(self.project, hermes_home=profile)
        with learning.connection(source) as db:
            bindings = {'one': self.loaded[0]['snapshot_hash']}
            if task:
                facts = {'family': case, 'input': value, 'output': 'a' * 64, 'checks': ['verified']}
                if alias:
                    facts['normalized_body'] = alias
                receipt = {'bindings': bindings, 'writer': 'write', 'tools': ['write'], 'events': ['write'],
                           'result': facts}
                db.execute("INSERT INTO task_checks VALUES(?,?,?,?,?,'verified',?)",
                           (*key, source['fingerprint'], '{}', json.dumps(receipt)))
            else:
                proof = {'provenance': 'native', 'case_id': case, 'skill': 'one', 'version': bindings['one'],
                         'input_hash': journal._digest(value), 'artifacts': {'result': 'a' * 64},
                         'tool_event_hashes': ['b' * 64]}
                write_observation(db, *key, 'check', 'failure' if failed else 'success', 'table', 'row', bindings=bindings,
                                  case_id=case, details={'proof': proof})
            journal._verdicts(db, journal._keys(db, source, key)[1], key, bindings)
        return source

    def assessment_rows(self, config):
        from scripts.learning_assessment import current_assessment

        with learning.connection(config) as db:
            report = current_assessment(db, config)
        return sorted((v['loaded_tasks'], v['resources']['tokens']['total'], len(v['recent']))
                      for v in report['versions'])

    def priority(self, *, previous=None, config=None, turns=None):
        from scripts.learning_outcomes import publication_outcomes

        with learning.connection(self.config) as db:
            compare = publication_outcomes(db, config or self.config, turns=turns)
            return compare('one', self.loaded[0]['snapshot_hash'], previous)

    def checked_report(self, label, answer, *, profile=None):
        source, dest = f'evals/{label}.json', f'outputs/{label}.json'
        write_json(self.project / source, [dict(name='one', status='blocked')] * 2 + [dict(name='two', status='ok')])
        prompt = (f'List blocked check names for {label}. Input {source} is a JSON array with name and status fields. '
                  f'Write a JSON array of distinct names with status exactly blocked to {dest}.')
        key = ('hermes' if profile else 'codex', label, 'work')
        learning.observe(self.project, *key, 'user', prompt, [], hermes_home=profile)
        write_json(self.project / dest, ['one'])
        command = f"""jq '[.[] | select(.status == "blocked") | .name] | unique' {source} > {dest}"""
        event = dict(tool='command', status='unknown', completed=True, id='run',
                     native_command=dict(command=command, output='', cwd=str(self.project), exit_code=0, start=2, end=3))
        journal = dict(client='hermes' if profile else 'codex_cli', reads=self.loaded[:1])
        learning.observe(self.project, *key, 'assistant', answer, self.loaded[:1], hermes_home=profile,
                         tool_events=[event], capture_facts={'journal': journal})
        config = learning.config_for(self.project, hermes_home=profile)
        with learning.connection(config) as db:
            row = db.execute("SELECT status,receipt FROM task_checks WHERE session=?", (label,)).fetchone()
            self.assertEqual(row['status'], 'verified')
            return config, json.loads(row['receipt'])

    def test_count_proof_is_separate_from_successful_distinct_file(self):
        for label, answer in [('missing', '["one"]'), ('wrong', 'Blocked checks: 1'),
                              ('quote', 'Example: Blocked checks: 2'), ('good', 'Blocked checks: 2')]:
            with self.subTest(label=label):
                _, receipt = self.checked_report(label, answer)
                self.assertEqual('report' in receipt, label == 'good')
                self.assertNotIn('report', receipt['result'])
                self.assertNotIn('Blocked checks:', json.dumps(receipt))

    def test_only_automatic_hermes_sync_can_supply_and_refresh_a_checked_report(self):
        profile = self.profile('first')
        source, receipt = self.checked_report('fresh', 'Blocked checks: 2', profile=profile)
        learning.import_hermes(self.project, profile)
        with learning.connection(self.config) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='outcome_mirror_checks'").fetchone())
        self.assertEqual(self.priority()['active']['loaded_turns'], 0)
        learning.import_hermes(self.project, profile, completed_session='fresh', automatic=True)
        with learning.connection(self.config) as db:
            # The previous importer writes these seven columns positionally.
            db.execute('INSERT OR IGNORE INTO outcome_mirror_inputs SELECT ?,?,?,?,?,?,?',
                       tuple(db.execute('SELECT * FROM outcome_mirror_inputs').fetchone()))
            report, = db.execute('SELECT report FROM outcome_mirror_checks').fetchone()
            self.assertEqual(report, receipt['report']['target'])
            self.assertRegex(report, r'^[0-9a-f]{64}$')
        with learning.connection(source) as db:
            db.execute("UPDATE observed_turns SET answer='Changed' WHERE session='fresh'")
        learning.import_hermes(self.project, profile)
        with learning.connection(self.config) as db:
            self.assertEqual(tuple(db.execute('SELECT automatic,report FROM outcome_mirror_inputs '
                                              'JOIN outcome_mirror_checks USING(event_seq)').fetchone()),
                             (1, None))
            db.execute("DELETE FROM outcome_events WHERE kind='verdict'")
            self.assertFalse(db.execute('SELECT * FROM outcome_mirror_checks').fetchall())
        self.assertEqual(self.priority()['active']['loaded_turns'], 1)

    def test_paused_import_retracts_a_changed_reply_without_granting_a_new_one(self):
        profile = self.profile('first')
        source, _ = self.checked_report('fresh', 'Blocked checks: 2', profile=profile)
        learning.import_hermes(self.project, profile, completed_session='fresh', automatic=True)
        with learning.connection(source) as db:
            db.execute("UPDATE observed_turns SET answer='Changed' WHERE session='fresh'")
        self.policy['automation']['continuous_learning']['track_reuse_after_patch'] = False
        self.enable()
        self.cli('--hermes-home', str(profile), 'enable', str(self.project), '--auto-import')
        learning.import_hermes(self.project, profile)
        with learning.connection(self.config) as db:
            self.assertEqual(tuple(db.execute('SELECT report,receipt FROM outcome_mirror_checks').fetchone()),
                             (None, None))

    def test_hermes_rechecks_late_feedback_after_tracking_resumes(self):
        profile = self.profile('first')
        source, _ = self.checked_report('fresh', 'Blocked checks: 2', profile=profile)

        def tracking(value):
            self.policy['automation']['continuous_learning']['track_reuse_after_patch'] = value
            self.enable()
            self.cli('--hermes-home', str(profile), 'enable', str(self.project), '--auto-import')

        def check(passed, *, automatic=True):
            learning.import_hermes(self.project, profile, completed_session='fresh', automatic=automatic)
            active = self.priority()['active']
            self.assertEqual((active['measured_tasks'], active['first_pass'], active['corrections']),
                             (1, passed, 1 - passed))
            with learning.connection(self.config) as db:
                self.assertFalse(db.execute("SELECT 1 FROM outcome_events WHERE origin='feedback'").fetchone())

        check(1)
        tracking(False)
        self.turn('later', prompt='Correction: Always include the team.', target='work',
                  session='fresh', profile=profile, harness='hermes')
        tracking(True)
        check(1, automatic=False)
        for _ in range(2):
            check(0)
        check(0, automatic=False)
        tracking(False)
        with learning.connection(source) as db:
            self.assertEqual(db.execute("DELETE FROM observations WHERE kind='correction'").rowcount, 1)
        learning.import_hermes(self.project, profile)
        with learning.connection(self.config) as db:
            self.assertFalse(db.execute('SELECT 1 FROM outcome_mirror_feedback').fetchone())
        tracking(True)
        check(1, automatic=False)
        check(1)
        # Retraction of a verdict never destroys the imported experience.
        self.assertEqual(len(self.imported_corrections()[1]), 1)

    def test_priority_uses_only_auto_verified_hermes_receipts(self):
        profile = self.profile('first')
        source = self.checked_profile_turn(profile, 's', 'sample', failed=True)
        learning.import_hermes(self.project, profile)
        self.assertEqual(self.priority()['active']['loaded_turns'], 0)
        for _ in range(2):
            learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        outcome = self.priority()
        with learning.connection(source) as db:
            from scripts.learning_outcomes import publication_outcomes
            direct = publication_outcomes(db, source)('one', self.loaded[0]['snapshot_hash'], None)
        self.assertTrue(direct['risk'])
        self.assertEqual(outcome['active'], direct['active'])
        self.assertEqual(outcome['signals'], ['independently_checked_failure'])
        self.assertTrue(outcome['risk'])
        learning.import_hermes(self.project, profile)
        self.assertEqual(self.priority(), outcome)
        self.assertEqual(self.priority(config={**self.config, 'excluded_skills': ['one']})['active']['loaded_turns'], 0)
        self.assertEqual(self.priority(config={**self.config, 'continuous_disabled': True}), {})
        with learning.connection(source) as db:
            db.execute("DELETE FROM observations WHERE kind='failure'")
        learning.import_hermes(self.project, profile)
        self.assertFalse(self.priority()['risk'])
        self.assertEqual(self.priority()['active']['unmeasured_loads'], 1)

    def test_priority_folds_only_within_the_same_hermes_profile_and_input(self):
        for name in ('first', 'second'):
            profile = self.profile(name)
            for session in ('s', 'other'):
                self.checked_profile_turn(profile, session, 'sample', failed=name == 'second')
                learning.import_hermes(self.project, profile, completed_session=session, automatic=True)
        result = self.priority()
        self.assertTrue(result['risk'])
        active = result['active']
        self.assertEqual((active['loaded_turns'], active['measured_tasks'], active['first_pass'], active['failures']),
                         (4, 2, 1, 1))
        with learning.connection(self.config) as db:
            self.assertFalse(db.execute("SELECT 1 FROM messages WHERE bindings!='{}'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM task_checks").fetchone())

    def test_priority_retracts_a_mirrored_pass_only_for_linked_auto_feedback(self):
        profile = self.profile('first')
        self.checked_profile_turn(profile, 's', 'sample', task=True)
        learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        self.assertEqual(self.priority()['active']['first_pass'], 1)
        self.turn('fix', prompt='Fix the sample.', target='work', harness='hermes', profile=profile)
        learning.import_hermes(self.project, profile)
        self.assertEqual(self.priority()['active']['first_pass'], 1)
        learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        active = self.priority()['active']
        self.assertEqual((active['first_pass'], active['corrections'], active['measured_tasks']), (0, 1, 1))
        self.assertFalse(self.priority()['risk'])

    def test_priority_rejects_a_new_manual_failure_even_with_existing_message_links(self):
        profile = self.profile('first')
        source = self.checked_profile_turn(profile, 's', 'sample')
        learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        with learning.connection(source) as db:
            from scripts import learning_journal as journal
            db.execute("DELETE FROM outcome_events WHERE kind='verdict'")
            db.execute("UPDATE observations SET kind='failure' WHERE kind='success'")
            key = ('hermes', 's', 'work')
            journal._verdicts(db, journal._keys(db, source, key)[1], key, {'one': self.loaded[0]['snapshot_hash']})
        learning.import_hermes(self.project, profile)
        self.assertFalse(self.priority()['risk'])
        learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        self.assertTrue(self.priority()['risk'])

    def test_priority_ignores_plain_reads_and_checks_aliases_without_combining_sessions(self):
        profile = self.profile('first')
        self.turn('work', session='plain', harness='hermes', loaded=self.loaded[:1], profile=profile)
        learning.import_hermes(self.project, profile, completed_session='plain', automatic=True)
        self.assertFalse(self.priority()['risk'])
        self.assertEqual(self.priority()['active']['unmeasured_loads'], 1)
        for session in ('s', 'other'):
            self.checked_profile_turn(profile, session, session, task=True, alias='same')
            learning.import_hermes(self.project, profile, completed_session=session, automatic=True)
        active = self.priority()['active']
        self.assertEqual((active['loaded_turns'], active['measured_tasks'], active['first_pass']), (3, 1, 1))

    def test_auto_priority_uses_matching_profile_across_versions(self):
        profile, other = self.profile('first'), self.profile('second')
        self.checked_profile_turn(profile, 'same-id', 'first')
        learning.import_hermes(self.project, profile, completed_session='same-id', automatic=True)
        old = self.loaded[0]['snapshot_hash']
        source = Path(self.loaded[0]['path'])
        source.write_text(source.read_text() + 'Revised.\n')
        self.loaded = sorted(learning.source_inventory(self.config), key=lambda item: item['path'])
        self.checked_profile_turn(other, 'same-id', 'second', failed=True)
        learning.import_hermes(self.project, other, completed_session='same-id', automatic=True)
        result = self.priority(previous=old)
        self.assertEqual(result['matched_families'], 0)
        self.assertEqual(result['signals'], ['independently_checked_failure'])
        self.checked_profile_turn(profile, 'new', 'second', failed=True)
        learning.import_hermes(self.project, profile, completed_session='new', automatic=True)
        matched = self.priority(previous=old)
        self.assertEqual(matched['matched_families'], 1)
        self.assertEqual(matched['matched_measured_tasks'], {'active': 1, 'previous': 1})
        self.assertEqual(matched['observed_trend'], 'lower_observed_first_pass')

    def test_first_publication_filters_both_hermes_records_by_the_linked_profile(self):
        self.check_first_publication_profiles()

    def test_exact_hermes_copy_has_one_witness_and_either_valid_period(self):
        self.check_first_publication_profiles(same=True)

    def test_withholding_a_second_hermes_copy_excludes_both_forms_without_changing_owner(self):
        from scripts import learning_outcomes, learning_periodic, learning_repairs

        self.check_first_publication_profiles(same=True)
        version = self.loaded[0]['snapshot_hash']
        with learning.connection(self.config) as db:
            later, = [r for r in learning_outcomes._journal_reads(db, mirrors=True)
                      if r['skill'] == 'one' and r['started_at_ms'] == 21]
            facts = [dict(observation_ids=[], client='hermes', profile_id=later['profile_id'],
                          attempt_id=later['id'], verdicts=['correction'])]
            self.assertFalse(learning_repairs.observation_ids(db, 'one', version, facts))
            blocked = learning_repairs.repair_exclusions(db, 'one', version, dict(withheld=facts), recurring=False)
            self.assertEqual(len(blocked), 1)
            facts[0].update(role='current', basis='repeated_problem')
            confirmed = dict(evidence=facts, risk=True)
            self.assertEqual(learning_repairs.repair_exclusions(db, 'one', version, confirmed, recurring=True), blocked)
            self.assertFalse(learning_repairs.repair_exclusions(db, 'one', version, confirmed, recurring=False))
            facts[0]['basis'] = 'linked_signal'
            self.assertFalse(learning_repairs.repair_exclusions(db, 'one', version, confirmed, recurring=True))
            self.assertFalse(learning_repairs.observation_ids(db, 'one', version, facts))
            reserved = learning_repairs.periodic_withheld(db, [dict(withheld_observation_ids=blocked)])
            self.assertFalse(learning_periodic._evidence(db, self.config, 'one', version, reserved=reserved))

    def check_first_publication_profiles(self, *, same=False):
        from scripts import learning_outcomes, learning_periodic
        from scripts.learning_journal import _digest

        version = self.loaded[0]['snapshot_hash']
        revision = dict(kind='revision', name='one', source_id=_digest(str(Path(self.loaded[0]['path']).parent)),
                        source_hash='a' * 64, candidate_hash=version, status='applied_manual', publication_ms=(10, 20))
        with learning.connection(self.config) as db:
            learning.record(db, 'prior', 'one', version, 'ab', 'codex', 's', 'task', 'family', 'status',
                            'failure', 'Wrong case.', True)
            db.execute("UPDATE evidence SET consumed=1")
        for label, stamp in [('earlier', 20), ('later', 21)]:
            column = 'same' if same else label
            note = f'Correction: Always include the {column} columns. [skillcraft-case:status]'
            profile = self.feedback_profile(label, note)
            with learning.connection(learning.config_for(self.project, hermes_home=profile)) as source:
                source.execute("""UPDATE outcome_attempts SET started_at_ms=?,finished_at_ms=? WHERE answer_seq IN
                               (SELECT seq FROM messages WHERE turn='task')""", (stamp, stamp))
            for _ in range(2):
                learning.import_hermes(self.project, profile, completed_session='same', automatic=True)
            with learning.connection(self.config) as db:
                turns = learning_outcomes.publication_turns(db, self.config, candidates=[revision])
                rows = learning_periodic._evidence(db, self.config, 'one', version, turns=turns.get(('one', version)))
            if label == 'earlier':
                self.assertEqual(rows, [])
        self.assertEqual([r['id'].split(':')[0] for r in rows], ['observation', 'evidence'])
        self.assertEqual([r['note'] for r in rows], [note, note])
        self.assertEqual([len(group) for group in self.imported_corrections()], [1, 1] if same else [2, 2])

    def test_auto_priority_separates_mirrors_from_project_training_and_earlier_publications(self):
        from scripts.learning_journal import _digest
        from scripts.learning_outcomes import period_rows, publication_turns

        profile = self.profile('first')
        source_id = _digest(str(Path(self.loaded[0]['path']).parent))
        current = self.loaded[0]['snapshot_hash']
        rows = [dict(kind='revision', name='one', source_id=source_id, source_hash=before, candidate_hash=after,
                     status='applied_manual', publication_ms=(stamp, stamp + 1))
                for before, after, stamp in [('a'*64, current, 10), (current, 'a'*64, 20), ('a'*64, current, 30)]]
        for session, stamp in [('first', 14), ('overlap', 30), ('unknown', None), ('latest', 35)]:
            source = self.checked_profile_turn(profile, session, 'sample', failed=True)
            with learning.connection(source) as db:
                db.execute("""UPDATE outcome_attempts SET started_at_ms=?,finished_at_ms=? WHERE answer_seq IN
                              (SELECT seq FROM messages WHERE session=?)""", (stamp, stamp, session))
            learning.import_hermes(self.project, profile, completed_session=session, automatic=True)
            with patch.object(learning, 'staged_candidates', return_value=rows):
                result = self.priority()
                self.assertEqual(result['risk'], session == 'latest')
                self.assertEqual(result['active']['loaded_turns'], int(session == 'latest'))
                with learning.connection(self.config) as db:
                    turns = publication_turns(db, self.config)
                unrelated = [{'harness': 'hermes', 'session': session, 'turn': 'work'}]
                self.assertFalse(period_rows(unrelated, turns['one', current]))

    def test_planner_prioritizes_automatic_hermes_failure_without_an_ab(self):
        from scripts import learning_periodic as periodic

        profile = self.profile('first')
        self.checked_profile_turn(profile, 's', 'sample', failed=True)
        config = {**self.config, 'automation': {**self.config['automation'], 'reflect': False, 'improve': True}}
        policy = {'mode': 'improve', 'include_existing': True, 'max_skills_per_batch': 1}
        active = {'one': ('z-target', self.loaded[0]['snapshot_hash']), 'two': ('a-control', self.loaded[1]['snapshot_hash'])}
        with patch.object(periodic, '_active_sources', return_value=active), patch.object(periodic, '_comparison_plans') as compare:
            for auto, expected in [(False, 'two'), (True, 'one')]:
                learning.import_hermes(self.project, profile, completed_session='s' if auto else None, automatic=auto)
                with learning.connection(self.config) as db:
                    periodic._ensure_review_state(db)
                    plan, = periodic._plans(config, db, policy)
                    self.assertEqual(plan['name'], expected)
                    self.assertEqual(plan['outcomes']['risk'], auto)
            compare.assert_not_called()

    def test_existing_mirror_without_auto_marker_is_unmeasured_until_auto_sync(self):
        profile = self.profile('first')
        self.checked_profile_turn(profile, 's', 'sample', failed=True)
        learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        with learning.connection(self.config) as db:
            if any(row[1] == 'automatic' for row in db.execute('PRAGMA table_info(outcome_mirror_inputs)')):
                db.execute('ALTER TABLE outcome_mirror_inputs DROP COLUMN automatic')
        self.assertEqual(self.priority()['active']['unmeasured_loads'], 1)
        self.assertFalse(self.priority()['risk'])
        learning.import_hermes(self.project, profile)
        self.assertFalse(self.priority()['risk'])
        learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        self.assertTrue(self.priority()['risk'])

    def test_auto_priority_keeps_mixed_checks_out_of_previously_passing_families(self):
        from scripts import learning_journal as journal
        from scripts.learning_observations import write_observation

        profile = self.profile('first')
        self.checked_profile_turn(profile, 'previous', 'prior')
        learning.import_hermes(self.project, profile, completed_session='previous', automatic=True)
        old = self.loaded[0]['snapshot_hash']
        source = Path(self.loaded[0]['path'])
        source.write_text(source.read_text() + 'Revised.\n')
        self.loaded = sorted(learning.source_inventory(self.config), key=lambda item: item['path'])
        version = self.loaded[0]['snapshot_hash']
        for session, failed in [('a', True), ('b', False)]:
            config = self.checked_profile_turn(profile, session, 'first', failed=failed, case='other' if failed else 'rows')
            key = ('hermes', session, 'work')
            with learning.connection(config) as db:
                case = 'rows' if failed else 'other'
                proof = {'provenance': 'native', 'case_id': case, 'input_hash': journal._digest('second'),
                         'skill': 'one', 'version': version, 'artifacts': {'result': 'b' * 64},
                         'tool_event_hashes': ['c' * 64]}
                write_observation(db, *key, 'additional', 'success' if failed else 'failure', 'table', 'row',
                                  bindings={'one': version}, case_id=case, details={'proof': proof})
                journal._verdicts(db, journal._keys(db, config, key)[1], key, {'one': version})
            learning.import_hermes(self.project, profile, completed_session=session, automatic=True)
            result = self.priority(previous=old)
            self.assertTrue(result['risk'])
            self.assertEqual(result['signals'], ['independently_checked_failure'])
            self.assertEqual(result['matched_families'], 0)

    def test_auto_priority_never_lends_a_task_correction_to_a_passing_artifact(self):
        from scripts import learning_journal as journal

        profile = self.profile('first')
        self.checked_profile_turn(profile, 'previous', 'prior')
        learning.import_hermes(self.project, profile, completed_session='previous', automatic=True)
        old = self.loaded[0]['snapshot_hash']
        source = Path(self.loaded[0]['path'])
        source.write_text(source.read_text() + 'Revised.\n')
        self.loaded = sorted(learning.source_inventory(self.config), key=lambda item: item['path'])
        bindings = {'one': self.loaded[0]['snapshot_hash']}
        for session in ('a', 'b'):
            config = self.checked_profile_turn(profile, session, session)
            key = ('hermes', session, 'work')
            facts = {'family': 'separate', 'input': 'other-' + session, 'output': 'd' * 64, 'checks': ['verified']}
            receipt = {'bindings': bindings, 'writer': 'write', 'tools': ['write'], 'events': ['write'],
                       'result': facts, 'corrected': True}
            with learning.connection(config) as db:
                db.execute("INSERT INTO task_checks VALUES(?,?,?,?,?,'verified',?)",
                           (*key, config['fingerprint'], '{}', json.dumps(receipt)))
                journal._verdicts(db, journal._keys(db, config, key)[1], key, bindings)
            learning.import_hermes(self.project, profile, completed_session=session, automatic=True)
        result = self.priority(previous=old)
        self.assertFalse(result['risk'])
        self.assertFalse(result['signals'])
        self.assertEqual(result['matched_families'], 0)
        self.assertEqual(result['active']['loaded_turns'], 2)

    def test_auto_mirror_folds_checked_inputs_without_discarding_deliveries(self):
        profile = self.profile('first')
        for session in ('s', 'different'):
            source = self.checked_profile_turn(profile, session, 'sample')
            for _ in range(2):
                learning.import_hermes(self.project, profile, completed_session=session, automatic=True)
        self.assertEqual(self.assessment_rows(source), [(1, 26, 2)])
        self.assertEqual(self.assessment_rows(self.config), [(1, 26, 2)])
        self.checked_profile_turn(profile, 'third', 'other')
        self.checked_profile_turn(profile, 'fourth', 'sample', case='different-case')
        learning.import_hermes(self.project, profile)
        self.assertEqual(self.assessment_rows(self.config), [(3, 52, 4)])

    def test_checked_task_aliases_survive_manual_then_automatic_sync(self):
        from scripts.learning_outcomes import publication_outcomes

        profile = self.profile('first')
        for session, value, alias in [('a', 'Synthetic literal', 'first alias'), ('b', 'second', 'first alias'),
                                      ('c', 'second', 'third alias')]:
            source = self.checked_profile_turn(profile, session, value, task=True, alias=alias)
        self.assertEqual(self.assessment_rows(source), [(1, 39, 3)])
        learning.import_hermes(self.project, profile)
        self.assertEqual(self.assessment_rows(self.config), [(1, 39, 3)])
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
            outcome = publication_outcomes(db, self.config)('one', self.loaded[0]['snapshot_hash'], None)
            self.assertFalse(outcome['risk'])
            self.assertEqual(outcome['active']['loaded_turns'], 0)
        for session in ('a', 'b', 'c'):
            learning.import_hermes(self.project, profile, completed_session=session, automatic=True)
        self.assertEqual(self.assessment_rows(self.config), [(1, 39, 3)])
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM task_checks").fetchone()[0], 0)
            self.assertFalse(db.execute("SELECT 1 FROM messages WHERE bindings!='{}'").fetchone())

    def test_two_profiles_with_equal_native_ids_keep_separate_checked_input_counts(self):
        for name in ('first', 'second'):
            profile = self.profile(name)
            for session in ('s', 'other'):
                self.checked_profile_turn(profile, session, 'same')
                learning.import_hermes(self.project, profile, completed_session=session, automatic=True)
        self.assertEqual(self.assessment_rows(self.config), [(1, 26, 2), (1, 26, 2)])

    def test_receipt_identity_is_opaque_and_expires_with_a_withdrawn_check(self):
        profile = self.profile('first')
        source = self.checked_profile_turn(profile, 's', 'unpublished literal', task=True, alias='private alias')
        learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        with learning.connection(self.config) as db:
            self.assertTrue(db.execute("SELECT 1 FROM sqlite_master WHERE name='outcome_mirror_inputs'").fetchone())
            row, = db.execute('SELECT event_seq,source_id,version,family,literal,normalized FROM outcome_mirror_inputs')
            for field in row[1:]:
                self.assertRegex(field, r'^[0-9a-f]{64}$')
            self.assertNotIn('private alias', str(tuple(row)))
            self.assertNotIn('unpublished literal', str(tuple(row)))
        with learning.connection(source) as db:
            db.execute("DELETE FROM task_checks WHERE session='s'")
        self.checked_profile_turn(profile, 'another', 'never admitted')
        self.policy['automation']['continuous_learning']['track_reuse_after_patch'] = False
        self.enable()
        self.cli('--hermes-home', str(profile), 'enable', str(self.project), '--auto-import')
        learning.import_hermes(self.project, profile)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_mirror_inputs').fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outcome_events WHERE kind='verdict'").fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_attempts').fetchone()[0], 1)

    def test_reimport_reconciles_normalized_identity_without_a_new_verdict(self):
        profile = self.profile('first')
        for value in ('first', 'second'):
            source = self.checked_profile_turn(profile, value, value, task=True)
        learning.import_hermes(self.project, profile)
        self.assertEqual(self.assessment_rows(self.config), [(2, 26, 2)])
        with learning.connection(source) as db:
            db.execute("""UPDATE task_checks SET receipt=json_set(receipt,'$.result.normalized_body','first')
                          WHERE session='second'""")
        for _ in range(2):
            learning.import_hermes(self.project, profile, completed_session='second', automatic=True)
        self.assertEqual(self.assessment_rows(source), [(1, 26, 2)])
        self.assertEqual(self.assessment_rows(self.config), [(1, 26, 2)])
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outcome_events WHERE kind='verdict'").fetchone()[0], 2)

    def test_checked_identity_replays_into_old_mirrors_without_new_events(self):
        profile = self.profile('first')
        for session in ('s', 't'):
            self.checked_profile_turn(profile, session, 'first')
        learning.import_hermes(self.project, profile)
        with learning.connection(self.config) as db:
            before = list(db.execute('SELECT * FROM outcome_events ORDER BY seq'))
            db.execute('DROP TRIGGER IF EXISTS outcome_mirror_input_removed')
            db.execute('DROP TABLE IF EXISTS outcome_mirror_inputs')
        self.assertEqual(self.assessment_rows(self.config), [(2, 26, 2)])
        learning.import_hermes(self.project, profile)
        self.assertEqual(self.assessment_rows(self.config), [(1, 26, 2)])
        with learning.connection(self.config) as db:
            self.assertEqual(before, list(db.execute('SELECT * FROM outcome_events ORDER BY seq')))
            db.execute('DELETE FROM outcome_attempts')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_mirror_inputs').fetchone()[0], 0)
            self.assertEqual(db.execute('PRAGMA quick_check').fetchone()[0], 'ok')

    def test_changed_receipt_is_not_valid_for_the_original_turn(self):
        self.expire_changed_receipts(paused=False)

    def test_paused_mirror_rechecks_only_previously_admitted_receipts(self):
        self.expire_changed_receipts(paused=True)

    def expire_changed_receipts(self, *, paused):
        profile = self.profile('first')
        source = self.checked_profile_turn(profile, 's', 'first', task=True)
        self.checked_profile_turn(profile, 't', 'first')
        learning.import_hermes(self.project, profile)
        with learning.connection(source) as db:
            db.execute("UPDATE task_checks SET receipt=json_set(receipt,'$.bindings.one',?)", ('f' * 64,))
            db.execute("UPDATE observations SET details='{}' WHERE kind='success'")
        if paused:
            self.checked_profile_turn(profile, 'deferred', 'new')
            self.policy['automation']['continuous_learning']['track_reuse_after_patch'] = False
            self.enable()
            self.cli('--hermes-home', str(profile), 'enable', str(self.project), '--auto-import')
        learning.import_hermes(self.project, profile)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outcome_events WHERE kind='verdict'").fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_mirror_inputs').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_attempts').fetchone()[0], 2)

    def test_paused_mirror_keeps_an_unchanged_receipt_without_learning_a_replacement(self):
        profile = self.profile('first')
        for value in ('unchanged', 'changed'):
            source = self.checked_profile_turn(profile, value, value, task=True)
        learning.import_hermes(self.project, profile)
        with learning.connection(self.config) as db:
            self.assertTrue(db.execute("SELECT 1 FROM sqlite_master WHERE name='outcome_mirror_inputs'").fetchone())
            retained = db.execute("SELECT * FROM outcome_mirror_inputs ORDER BY event_seq").fetchall()
            self.assertEqual(len(retained), 2)
        with learning.connection(source) as db:
            db.execute("""UPDATE task_checks SET receipt=json_set(receipt,'$.result.input','replacement')
                          WHERE session='changed'""")
        self.policy['automation']['continuous_learning']['track_reuse_after_patch'] = False
        self.enable()
        self.cli('--hermes-home', str(profile), 'enable', str(self.project), '--auto-import')
        learning.import_hermes(self.project, profile)
        with learning.connection(self.config) as db:
            self.assertEqual(list(db.execute('SELECT * FROM outcome_mirror_inputs')), retained[:1])

    def test_manual_mirror_later_binds_feedback_and_does_not_merge_profile_lifetimes(self):
        first, second = self.profile('first'), self.profile('second')
        for profile in (first, second):
            self.turn('same', loaded=self.loaded[:1], harness='hermes', profile=profile)
            self.turn('check', prompt='I verified it works.', target='same', harness='hermes', profile=profile)
            learning.import_hermes(self.project, profile)
            for _ in range(2):
                learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outcome_events WHERE kind='verdict'").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(DISTINCT review_seq) FROM outcome_events "
                                        "WHERE kind='verdict'").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(DISTINCT user_seq) FROM outcome_attempts").fetchone()[0], 4)
            db.execute("DELETE FROM messages WHERE session='s' AND role='user' AND turn='check'")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outcome_events WHERE kind='verdict'").fetchone()[0], 1)
            db.execute("DELETE FROM messages WHERE session='s' AND role='assistant' AND turn='same'")
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_attempts').fetchone()[0], 2)
        self.assertEqual(self.report()['attributed_tasks'], 1)

    def test_old_hermes_copy_cannot_restore_an_expired_result_or_task(self):
        profile = self.profile('original')
        self.turn('work', loaded=self.loaded[:1], harness='hermes', profile=profile)
        self.turn('check', prompt='I verified it works.', target='work', harness='hermes', profile=profile)
        learning.import_hermes(self.project, profile)
        copy = self.home / 'clone'
        self.copy_profile(profile, copy)
        for turn, count in (('check', 1), ('work', 0)):
            with learning.connection(learning.config_for(self.project, hermes_home=profile)) as db:
                db.execute("DELETE FROM messages WHERE turn=?", (turn,))
            learning.import_hermes(self.project, profile)
            self.assertEqual(self.report()['completed_turns'], count)
            for automatic in (False, True):
                result = learning.import_hermes(self.project, copy, completed_session='s', automatic=automatic)
                self.assertEqual(self.report()['attributed_tasks'], 0)
                self.assertEqual(self.report()['completed_turns'], count)
                self.assertEqual(result['reason'], 'duplicate_profile')
            config = learning.config_for(self.project, hermes_home=copy)
            self.assertNotIn('sync_pending', learning._hermes_view_inventory(config, copy, 's'))

    def test_replacement_by_another_bound_journal_expires_the_displaced_profile(self):
        profiles = self.profile('first'), self.profile('second')
        paths = []
        for profile in profiles:
            self.turn('work', harness='hermes', profile=profile, loaded=self.loaded[:1])
            learning.import_hermes(self.project, profile)
            paths.append(learning.config_for(self.project, hermes_home=profile)['state'] / 'journal.sqlite')
        self.assertEqual(self.report()['completed_turns'], 2)
        shutil.copyfile(paths[1], paths[0])
        for _ in range(2):
            result = learning.import_hermes(self.project, profiles[0])
            self.assertEqual(result['reason'], 'duplicate_profile')
            self.assertEqual(self.report()['completed_turns'], 1)
        learning.import_hermes(self.project, profiles[1])
        self.assertEqual(self.report()['completed_turns'], 1)

    def test_replaced_or_missing_profile_journal_retracts_only_its_own_mirror(self):
        first, second = self.profile('first'), self.profile('second')
        for profile in (first, second):
            self.turn('work', loaded=self.loaded[:1], harness='hermes', profile=profile)
            learning.import_hermes(self.project, profile)
        self.assertEqual(self.report()['completed_turns'], 2)
        source = learning.config_for(self.project, hermes_home=first)
        path = source['state'] / 'journal.sqlite'
        path.rename(path.with_suffix('.previous'))
        learning.import_hermes(self.project, first)
        self.assertEqual(self.report()['completed_turns'], 1)
        self.turn('new', loaded=self.loaded[:1], harness='hermes', profile=first)
        learning.import_hermes(self.project, first)
        self.assertEqual(self.report()['completed_turns'], 2)
        path.rename(path.with_suffix('.new'))
        with learning.connection(source):
            pass
        learning.import_hermes(self.project, first)
        self.assertEqual(self.report()['completed_turns'], 1)

    def test_manual_feedback_expires_on_source_removal_and_next_import(self):
        profile = self.profile('first')
        self.turn('work', loaded=self.loaded[:1], harness='hermes', profile=profile)
        self.turn('check', prompt='I verified it works.', target='work', harness='hermes', profile=profile)
        learning.import_hermes(self.project, profile)
        self.assertEqual(self.report()['attributed_tasks'], 1)
        with learning.connection(learning.config_for(self.project, hermes_home=profile)) as db:
            db.execute("DELETE FROM messages WHERE turn='check' AND role='assistant'")
        learning.import_hermes(self.project, profile)
        self.assertEqual(self.report()['attributed_tasks'], 0)
        self.assertEqual(self.report()['completed_turns'], 1)

    def test_partial_attribution_never_gives_a_local_skill_the_whole_joint_result(self):
        external = {'path': str(self.home / 'elsewhere' / 'SKILL.md'), 'hash': 'c' * 64, 'snapshot_hash': 'd' * 64}
        self.turn('work', loaded=[self.loaded[0], external])
        self.turn('confirmed', prompt='I verified it works.', target='work')
        report = self.report()
        self.assertEqual(report['applications'], 1)
        self.assertEqual(report['attributed_tasks'], 0)
        self.assertEqual(report['reasons']['unbound_read'], 1)
        self.assertEqual(report['versions'][0]['unknown'], 1)
        self.assertNotIn('elsewhere', json.dumps(report))

    def test_a_result_without_a_read_cannot_credit_a_later_unverified_attempt(self):
        self.turn('first', facts={'task_id': 'job'})
        self.turn('checked', prompt='I verified it works.', target='first')
        self.turn('later', loaded=self.loaded[:1], facts={'task_id': 'job'})
        report = self.report()
        self.assertEqual(report['applications'], 1)
        self.assertEqual(report['attributed_tasks'], 0)
        self.assertEqual(report['versions'][0]['unknown'], 1)
        self.assertEqual(report['first_pass'], 0)

    def profile(self, name):
        profile = self.home / name
        profile.mkdir()
        self.cli('--hermes-home', str(profile), 'enable', str(self.project), '--auto-import')
        return profile

    def test_hermes_mirror_preserves_identity_and_ignores_copies_and_duplicate_delivery(self):
        first = self.profile('first')
        second = self.profile('second')
        for profile in (first, second):
            self.turn('work', harness='hermes', profile=profile, loaded=self.loaded[:1], events=[
                {'id': 'a', 'tool': 'read', 'completed': True, 'status': 'error'}])
            self.turn('check', harness='hermes', profile=profile, prompt='I verified it works.', target='work')
            for _ in range(3):
                learning.import_hermes(self.project, profile, completed_session='s', automatic=True)
        copy = self.home / 'clone'
        self.copy_profile(first, copy)
        learning.import_hermes(self.project, copy)
        report = self.report()
        self.assertEqual((report['tasks'], report['attributed_tasks'], report['tool_errors']), (4, 2, 2))
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT COUNT(DISTINCT profile_id) FROM outcome_tasks').fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outcome_events WHERE kind='verdict'").fetchone()[0], 2)

    def test_hermes_pending_is_scoped_and_only_acknowledged_on_commit(self):
        profile = self.profile('pending')
        source = learning.config_for(self.project, hermes_home=profile)

        def pending(session):
            return learning._hermes_view_inventory(source, profile, session).get('sync_pending_turn')

        for session in ('one', 'two'):
            self.turn('work', harness='hermes', profile=profile, session=session, loaded=self.loaded)
            self.assertEqual(pending(session), 'work')
        with patch.object(learning, 'add_model_steps', side_effect=ValueError('sync interrupted')):
            with learning.connection(source) as db:
                db.execute("INSERT INTO model_steps VALUES ('hermes','one','work',1)")
            with self.assertRaisesRegex(ValueError, 'sync interrupted'):
                learning.import_hermes(self.project, profile, completed_session='one', automatic=True)
        self.assertEqual(pending('one'), 'work')
        learning.import_hermes(self.project, profile, completed_session='one', automatic=True)
        self.assertIsNone(pending('one'))
        self.assertEqual(pending('two'), 'work')
        self.assertIsNone(pending('unknown'))
