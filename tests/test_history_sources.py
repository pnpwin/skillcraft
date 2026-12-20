"""Cross-source contract tests. Real reader format fixtures live with their adapters."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from scripts import history_sources, learning, learning_batch, learning_history
from scripts.history_report import CONTRACT, queue_receipts
from scripts.learning_observations import SCHEMA
from scripts.utils import write_json


READERS = {
    'codex': 'scripts.codex_history.read_codex_history',
    'opencode': 'scripts.opencode_history.read_opencode_history',
    'hermes': 'scripts.hermes_session_history.read_hermes_history',
}
RULE = 'Remember: For future sessions, always preserve owner labels in meeting action lists.'
PRIVATE = 'Fixture-only text from the meeting notes.'


def dialogue(source, profile, *, request=RULE, answer='Acknowledged.'):
    return {'harness': source, 'history_profile': profile, 'session': 'same-session',
            'turns': [{'id': 'same-turn', 'user': request, 'assistant': answer}]}


def journal():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript(learning.SCHEMA + SCHEMA)
    return db


class SourceIdentityTests(unittest.TestCase):
    def save(self, data, **kwargs):
        rows, _ = learning_history.history_observations([data], ['same-turn'])
        return learning_history._store_observations(self.db, rows, **kwargs)

    def setUp(self):
        self.db = self.enterContext(closing(journal()))

    def test_legacy_repeated_rule_cannot_reuse_a_current_profile_binding(self):
        binding = {'visible': 'a' * 64}
        data = dialogue('codex', None)
        self.assertEqual(self.save(data)[0], 1)
        self.db.execute("UPDATE observations SET skill='visible',version=?", (binding['visible'],))
        self.db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                        "VALUES('codex','same-session','same-turn','assistant',?)", (json.dumps(binding),))
        self.db.execute("INSERT INTO history_message_profiles VALUES(last_insert_rowid(), 'current')")
        rows = self.db.execute('SELECT * FROM observations').fetchall()
        for publishing in (False, True):
            with self.subTest(publishing=publishing):
                self.assertFalse(learning_history.repeated_bindings_match({}, self.db, rows, publishing=publishing))
        self.assertFalse(learning_history.history_observations([data], db=self.db, excluded={'other'})[0])
        data['history_profile'] = 'current'
        self.assertTrue(learning_history.history_observations([data], db=self.db, excluded={'other'})[0])

    def test_native_ids_are_scoped_but_identical_lessons_use_one_budget_slot(self):
        for source in READERS:
            for profile in ('first', 'second'):
                data = dialogue(source, profile)
                self.assertEqual(self.save(data)[0], 1)
                self.assertEqual(self.save(data)[0], 0)
        rows = self.db.execute('SELECT * FROM observations').fetchall()
        self.assertEqual(len(rows), 6)
        self.assertEqual({(r['harness'], json.loads(r['details'])['history_profile']) for r in rows},
                         {(name, profile) for name in READERS for profile in ('first', 'second')})
        self.assertEqual({(r['session'], r['turn']) for r in rows}, {('same-session', 'same-turn')})
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0], 1)

    def test_changes_beyond_the_excerpt_cannot_refresh_an_earlier_proof(self):
        for index, (request, changed) in enumerate(((RULE, 'assistant'), (PRIVATE, 'assistant'), (PRIVATE, 'user'))):
            data = dialogue('hermes', str(index), request=request, answer='Long answer ' + 'extra ' * 500)
            if changed == 'user':
                data['turns'][0]['user'] += 'text ' * 500
            self.assertEqual(self.save(data)[0], 1)
            before = list(map(tuple, self.db.execute('SELECT * FROM observations')))
            data['turns'][0][changed] += ' changed'
            deliveries = []
            self.assertEqual(self.save(data, deliveries=deliveries), (0, []))
            self.assertEqual(deliveries[0]['status'], 'source_changed')
            self.assertEqual(list(map(tuple, self.db.execute('SELECT * FROM observations'))), before)

    def test_replay_resumes_only_its_exact_work_and_reports_verified_outcomes(self):
        data = dialogue('hermes', 'profile')
        created, ids = self.save(data)
        self.assertEqual((created, len(ids)), (1, 1))
        self.assertEqual(self.save(data), (0, ids))
        self.db.execute("UPDATE after_turn_queue SET status='running'")
        self.assertEqual(self.save(data), (0, ids))
        self.db.execute("UPDATE after_turn_queue SET status='done'")
        self.assertEqual(self.save(data), (0, []))
        self.assertEqual(queue_receipts(self.db, ids)[0]['outcome'], 'unknown')
        learning_batch._ensure_schema(self.db)
        self.db.execute("UPDATE after_turn_queue SET batch_id=7")
        self.db.execute("INSERT INTO learning_batches(id,status,created_at,updated_at,after_turn_id) "
                        "VALUES(7,'done','a','b',?)", ids)
        result = json.dumps({'status': 'needs_review', 'candidate': {'candidate_id': 'draft-1', 'reason': PRIVATE}})
        self.db.execute("INSERT INTO learning_batch_items(batch_id,ordinal,operation,name,topic,source_table,"
                        "row_ids,status,result,updated_at) VALUES(7,0,'reflect','n','t','observations','[10]','done',?,'a')",
                        (result,))
        self.assertEqual(queue_receipts(self.db, ids)[0]['outcome'], 'unknown')
        self.db.execute("UPDATE learning_batch_items SET row_ids='[1]'")
        self.assertEqual(queue_receipts(self.db, ids), [
            {'queue_id': ids[0], 'queue_status': 'done', 'batch_id': 7,
             'outcome': 'needs_review', 'candidate_id': 'draft-1'}])
        self.assertEqual(self.save(data), (0, []))

    def test_exclusion_bindings_do_not_cross_clients_or_hermes_profiles(self):
        self.db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                        "VALUES('codex','same-session','same-turn','assistant',?)", (json.dumps({'other': 'f' * 64}),))
        self.db.execute("INSERT INTO history_message_profiles VALUES(last_insert_rowid(), 'profile')")
        for name in READERS:
            data = dialogue(name, 'profile')
            rows, _ = learning_history.history_observations([data], db=self.db, excluded={'opted-out'})
            self.assertEqual(bool(rows), name == 'codex')
        self.db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                        "VALUES('opencode','same-session','same-turn','assistant',?)", (json.dumps({'ok': 'a' * 64}),))
        self.db.execute("INSERT INTO history_message_profiles VALUES(last_insert_rowid(), 'profile')")
        data = dialogue('opencode', 'profile')
        self.assertTrue(learning_history.history_observations([data], db=self.db, excluded={'opted-out'})[0])
        from scripts.learning_journal import opencode_exclusion
        root = Path.cwd()
        opencode_exclusion(self.db, {'root': root}, ('opencode', 'same-session', 'same-turn'), None, remember=True)
        self.assertFalse(learning_history.history_observations([data], db=self.db, root=root)[0])


class HistoryContractTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.home / 'work'
        self.project.mkdir()
        (self.project / '.git').mkdir()
        self.profiles = {'codex': self.home / '.codex', 'opencode': self.home / '.local/share/opencode',
                         'hermes': self.home / '.hermes'}
        for path in self.profiles.values():
            path.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home), 'XDG_DATA_HOME': str(self.home / '.local/share'),
                                                  'HERMES_HOME': str(self.profiles['hermes'])}))
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch('scripts.learning.register_enrollment'))
        self.enterContext(patch('scripts.runtime.run_model', side_effect=AssertionError('unexpected model call')))
        self.state = learning.learning_state(self.project)
        self.journal = self.state / 'journal.sqlite'
        self.configure()

    def configure(self, runtime='codex', **options):
        model = {'codex': 'fixture', 'opencode': 'test/fixture', 'hermes': 'test:fixture'}[runtime]
        policy = {'reflect': True, 'create': True, 'auto_apply': False, 'ab_before_apply': False,
                  'harnesses': {runtime: {'model': model}}, **options}
        write_json(self.project / learning.CONFIG, {
            'schema_version': 1, 'enabled': True, 'sources': ['sessions'], 'selection': 'all', 'automation': policy})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
            self.enable_hermes(self.profiles['hermes'])

    def enable_hermes(self, path):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['--hermes-home', str(path), 'enable', str(self.project)]), 0)

    def cli(self, name, *options, profile=None, session='native', turn='edit'):
        arguments = ['import-history', str(self.project), '--source', name, '--json', '--session', session,
                     '--profile', str(profile or self.profiles[name])]
        if turn:
            arguments.extend(['--turn', turn])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = learning.main([*arguments, *options])
            except SystemExit as error:  # argparse exits before dispatching invalid combinations.
                code = error.code
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertNotIn(PRIVATE, out.getvalue() + err.getvalue())
        self.assertNotIn(str(self.home), out.getvalue() + err.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual(report['contract'], CONTRACT)
        return code, report

    def reader(self, project, ids, settings, *, scope_check, turn_ids, include_owner_input):
        self.assertEqual(project, self.project)
        scope_check(self.project)
        return [{'session': sid, 'turns': [
            {'id': 'first', 'user': PRIVATE + ' Make an action list.', 'assistant': 'An incomplete action list.'},
            {'id': 'edit', 'user': 'Please retain each owner beside the action.', 'assistant': 'Updated.'},
        ]} for sid in ids]

    def test_preview_uses_native_source_independently_of_learning_executor(self):
        for runtime in READERS:
            self.configure(runtime)
            # Enrollment can initialize an empty journal. Exercise a first
            # preview before a journal exists as well as an existing one below.
            self.journal.unlink(missing_ok=True)
            for name in READERS:
                with self.subTest(runtime=runtime, source=name), patch(READERS[name], side_effect=self.reader) as called:
                    code, report = self.cli(name, '--preview')
                    self.assertEqual((code, report['status'], report['eligible_turns']), (0, 'preview', 1))
                    self.assertEqual((report['source'], report['deliveries'], report['queue']), (name, [], []))
                    self.assertEqual(called.call_count, 1)
                    self.assertEqual(called.call_args.kwargs['turn_ids'], ['edit'])
                    self.assertFalse(self.journal.exists())

    def test_cron_replays_with_no_message_activity_and_no_excerpt_in_json(self):
        with patch(READERS['opencode'], side_effect=self.reader):
            for expected in [1, 0, 0]:
                code, report = self.cli('opencode')
                self.assertEqual((code, report['imported']), (0, expected))
                self.assertEqual(report['deliveries'][0]['anchor'], 'first')
                self.assertEqual(report['deliveries'][0]['turn'], 'edit')
                self.assertEqual(report['queue'][0]['queue_id'], 1)
            before = self.journal.read_bytes()
            self.assertEqual(self.cli('opencode', '--preview')[0], 0)
            self.assertEqual(self.journal.read_bytes(), before)
            with closing(sqlite3.connect(self.journal)) as db:
                self.assertEqual(db.execute('SELECT harness,session,turn,kind FROM observations').fetchall(),
                                 [('opencode', 'native', 'first', 'historical_context')])
                self.assertEqual(db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0], 1)
                for table in ('messages', 'observed_turns', 'activity_checkpoints', 'model_steps', 'evidence'):
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0], 0)
            with patch('scripts.learning_worker.work_imported_history',
                       return_value=[{'queue_id': 1, 'status': 'scheduled_due', 'items': []}]) as worker:
                code, result = self.cli('opencode', '--run')
                self.assertEqual((code, result['reason']), (4, 'reflect_pending'))
                self.assertEqual(worker.call_args.args[-1], [1])

    def test_json_contract_rejects_bad_options_and_does_not_replace_changed_source(self):
        code, invalid = self.cli('codex', '--run', '--preview')
        self.assertEqual((code, invalid['reason'], invalid['source']), (2, 'invalid_arguments', None))
        with patch(READERS['codex'], side_effect=self.reader):
            code, saved = self.cli('codex')
            self.assertEqual(code, 0)
            code, missing = self.cli('codex', turn='missing')
            self.assertEqual((code, missing['reason']), (2, 'turn_missing_or_incomplete'))

        def changed(*args, **kwargs):
            sessions = self.reader(*args, **kwargs)
            sessions[0]['turns'][-1]['assistant'] = 'A different answer.'
            return sessions

        with patch(READERS['codex'], side_effect=changed):
            code, blocked = self.cli('codex', '--run')
        self.assertEqual((code, blocked['reason'], blocked['imported']), (3, 'source_changed', 0))
        self.assertFalse(blocked['queue'])
        schema = json.loads((Path(learning.__file__).parents[1] / 'references/history-import.schema.json').read_text())
        props = schema['properties']
        self.assertEqual(props['contract']['const'], CONTRACT)
        for report in (invalid, saved, missing, blocked):
            required = schema['required'] if report['status'] == 'error' else [
                *schema['required'], *schema['else']['required']]
            self.assertEqual(set(report), set(required))
            for key in ('status', 'source', 'reason'):
                self.assertIn(report[key], props[key]['enum'])
            for item in report.get('deliveries', []):
                self.assertIn(item['status'], schema['$defs']['delivery']['properties']['status']['enum'])

    def test_non_interactive_errors_have_no_native_text_or_private_paths(self):
        before = self.journal.read_bytes() if self.journal.is_file() else None
        for error, code in ((RuntimeError(PRIVATE), 1), (ValueError(PRIVATE), 2), (sqlite3.Error(PRIVATE), 1)):
            with self.subTest(error=type(error)), patch(READERS['codex'], side_effect=error):
                actual, report = self.cli('codex', '--preview')
                self.assertEqual((actual, report['status']), (code, 'error'))
        self.assertEqual(self.journal.read_bytes() if self.journal.is_file() else None, before)

    def test_legacy_queue_cannot_clear_current_exclusions_with_names_alone(self):
        from scripts import learning_reflection

        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            # The old Codex journal saved names with neither a profile nor
            # a content digest. An update must not infer the original profile.
            source = dialogue('codex', None, request=PRIVATE)
            observations, _ = learning_history.history_observations([source], ['same-turn'])
            observations[0]['details']['history_bindings'] = ['visible']
            inserted, jobs = learning_history._store_observations(db, observations)
            self.assertEqual((inserted, len(jobs)), (1, 1))
            rows = db.execute('SELECT * FROM observations').fetchall()
            witness = db.execute('SELECT witness FROM after_turn_queue WHERE id=?', jobs).fetchone()[0]
            self.assertEqual(learning_reflection._without_excluded(db, rows, set()), rows)
            history_sources.require_archived_profiles(config, rows)
            config['excluded_skills'] = ['other']
            with self.subTest(gate='batch'):
                self.assertEqual(learning_reflection._without_excluded(db, rows, {'other'}), [])
            with self.subTest(gate='preflight'), self.assertRaises(ValueError):
                history_sources.require_archived_profiles(config, rows)
            with self.subTest(gate='owner reread'), self.assertRaises(ValueError):
                history_sources.resolve_source(config, 'codex', None)
            with (patch('scripts.runtime.run_model') as model, patch('scripts.runtime.require_model_consent'),
                  patch('scripts.learning_reflection._evidence', wraps=learning_reflection._evidence) as evidence):
                result = learning_reflection.reflect(config, db, rows[0]['topic'], rows, 1, 'item',
                                                     early_witness=witness)
                model.assert_not_called()
                evidence.assert_not_called()
                self.assertIn(result['status'], {'no_evidence', 'reflection_preflight_error'})

    def test_wrong_profile_or_scope_never_reaches_a_reader(self):
        other = self.home / 'other'
        other.mkdir()
        for name in READERS:
            with self.subTest(source=name), patch(READERS[name]) as read:
                self.assertEqual(self.cli(name, '--preview', profile=other)[0], 2)
                self.assertEqual(self.cli(name, '--preview', profile=self.project)[0], 2)
                read.assert_not_called()
        self.configure(permissions={'capture': False})
        with patch(READERS['codex']) as read:
            self.assertEqual(self.cli('codex', '--run')[0], 2)
            read.assert_not_called()

    def test_history_reader_receives_enrolled_read_limits_without_model_settings(self):
        for name in ('opencode', 'hermes'):
            source = history_sources.HistorySource(name, self.profiles[name])
            config = learning.config_for(self.project)
            config['automation']['harnesses'][name] = {
                'model': 'not-part-of-intake', 'max_sessions': 3, 'max_turns': 2,
            }
            with self.subTest(source=name), patch(READERS[name], side_effect=self.reader) as called:
                history_sources.read_sessions(config, source, ['native'], [], scope_check=lambda _: None)
                self.assertEqual(called.call_args.args[2],
                                 {'profile': source.profile, 'max_sessions': 3, 'max_turns': 2})

    def test_late_opencode_exclusion_stops_both_context_turns_before_launch_and_retry(self):
        from scripts.learning_journal import opencode_exclusion
        from scripts.runtime import ModelLaunchDenied, model_inputs, require_model_consent

        with patch(READERS['opencode'], side_effect=self.reader):
            for target in ('first', 'edit'):
                with self.subTest(target=target), model_inputs():
                    code, saved = self.cli('opencode', session=target)
                    self.assertEqual((code, saved['imported']), (0, 1))
                    config = learning.config_for(self.project)
                    with learning.connection(config) as db:
                        rows = db.execute('SELECT * FROM observations WHERE session=?', (target,)).fetchall()
                    history_sources.require_archived_profiles(config, rows)
                    require_model_consent()
                    with learning.connection(config) as db:
                        opencode_exclusion(db, config, ('opencode', target, target), None, remember=True)
                    with self.assertRaises(ModelLaunchDenied):
                        require_model_consent()
                    with self.assertRaises(ValueError):
                        history_sources.require_archived_profiles(config, rows)

    def test_revoked_profile_cannot_save_or_reach_reflect(self):
        profile = self.profiles['hermes']
        marker = learning.learning_state(self.project, profile) / 'enabled'

        def revoke(*args, **kwargs):
            result = self.reader(*args, **kwargs)
            marker.unlink()
            return result

        with patch(READERS['hermes'], side_effect=revoke):
            self.assertEqual(self.cli('hermes', '--run')[0], 2)
        self.enable_hermes(profile)
        with patch(READERS['hermes'], side_effect=self.reader):
            code, report = self.cli('hermes')
            self.assertEqual((code, report['imported']), (0, 1))
        from scripts.runtime import ModelLaunchDenied, model_inputs, require_model_consent

        with closing(sqlite3.connect(self.journal)) as db, model_inputs():
            db.row_factory = sqlite3.Row
            rows = db.execute('SELECT * FROM observations').fetchall()
            self.assertEqual(len(rows), 1)
            config = learning.config_for(self.project)
            history_sources.require_archived_profiles(config, rows)
            require_model_consent()
            marker.unlink()
            with self.assertRaises(ModelLaunchDenied):
                require_model_consent()
            with self.assertRaises(ValueError):
                history_sources.require_archived_profiles(config, rows)

    def test_profile_switch_cannot_reuse_live_skill_bindings_or_relabel_an_old_message(self):
        skill = self.project / '.agents/skills/notes/SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_text('---\nname: notes\ndescription: Meeting action lists.\n---\nKeep owners.\n')
        self.configure()
        config = learning.config_for(self.project)
        version = learning.tree_hash(skill.parent)
        loaded = [{'path': str(skill), 'hash': learning.digest(skill), 'snapshot_hash': version}]
        self.assertEqual(learning.binding(config, loaded), {'notes': version})
        config['excluded_skills'] = ['unrelated']
        for name in ('opencode', 'codex'):
            with (self.subTest(source=name), patch('scripts.learning.wake'),
                  patch('scripts.learning_home.dispatch')):
                directory = self.profiles[name]
                other = self.home / 'elsewhere' / directory.name
                other.mkdir(parents=True)
                def switch(path):
                    return patch.dict(os.environ, {'XDG_DATA_HOME': str(path.parent), 'CODEX_HOME': str(path)})

                def read(path):
                    data = [dialogue(name, history_sources.HistorySource(name, path).identity)]
                    with learning.connection(config) as db:
                        observations, _ = learning_history.history_observations(
                            data, db=db, excluded=config['excluded_skills'])
                        repeated = learning_history._repeated_evidence(config, db, data, ['same-turn'])
                    return len(observations), len(repeated)

                def capture():
                    return learning.observe(self.project, name, 'same-session', 'same-turn', 'assistant',
                                            'Acknowledged.', loaded, artifact_snapshot=False)

                with switch(directory):
                    self.assertTrue(capture())
                    self.assertEqual(read(directory), (1, 1))
                with switch(other):
                    self.assertEqual(read(other), (0, 0))
                    self.assertFalse(capture())
                    self.assertEqual(read(other), (0, 0))
                self.assertEqual(read(directory), (1, 1))
                with learning.connection(config) as db:
                    db.execute('DELETE FROM messages WHERE harness=?', (name,))
                    self.assertFalse(db.execute('SELECT 1 FROM history_message_profiles').fetchone())
                    db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                               "VALUES(?,'same-session','same-turn','assistant',?)", (name, json.dumps({'notes': version})))
                self.assertEqual(read(directory), (0, 0))

    def _repeated_cycle(self, source, save_first):
        from hashlib import sha256

        # Give each case different standalone content so its ordinary queue
        # can only have been created by this cycle.
        sid = source + ('-ordinary' if save_first else '-paired')
        text = f'Remember: For future sessions, always preserve owners in {sid} action lists.'
        profile = self.profiles[source]
        scope = learning.config_for(self.project, hermes_home=profile if source == 'hermes' else None)
        with learning.connection(scope) as db:
            for tid in ('one', 'two'):
                native = tid
                if source == 'hermes':
                    native = 'live-' + tid
                    db.execute('INSERT INTO hermes_replies VALUES (?,?,?)',
                               (sid, native, sha256(f'reply-{sid}-{tid}'.encode()).hexdigest()))
                message = db.execute("INSERT INTO messages(harness,session,turn,role,bindings) VALUES(?,?,?,'assistant',?)",
                                     (source, sid, native, json.dumps({'example': 'a' * 64})))
                if source != 'hermes':
                    db.execute('INSERT INTO history_message_profiles VALUES(?,?)',
                               (message.lastrowid, history_sources.HistorySource(source, profile).identity))

        def reader(project, ids, settings, *, scope_check, **kwargs):
            scope_check(self.project)
            return [{'session': sid, 'turns': [
                {'id': tid, 'user': text, 'assistant': 'Acknowledged ' + tid, 'assistant_uid': f'reply-{sid}-{tid}'}
                for tid in ('one', 'two')]}]

        def review(config, evidence, attempt):
            self.assertEqual(len(evidence), 2)
            return [{'rule': text, 'applies_when': 'Compiling action lists.', 'reason': 'Repeated teaching.',
                     'evidence': [{'source_id': x['id'], 'request_quote': x['request'], 'outcome_quote': x['outcome']}
                                  for x in evidence]}]

        def invoke(**kwargs):
            return learning_history.import_history(self.project, [sid], turn_ids=['one', 'two'],
                                                   source=source, profile=profile, **kwargs)

        with (patch(READERS[source], side_effect=reader),
              patch('scripts.learning_history_repeated.review_repeated', side_effect=review) as model,
              patch('scripts.learning_worker.work_imported_history', return_value=[]) as worker):
            first = invoke()['queued'] if save_first else None
            initial = invoke(reflect_repeated=True)
            again = invoke(reflect_repeated=True)
            self.assertEqual((model.call_count, again['status']), (1, 'already_reflected'))
            self.assertEqual(initial['lessons'][0]['source_ids'], again['lessons'][0]['source_ids'])
            self.assertFalse(again['lessons'][0]['historical_context_review_only'])
            worker.reset_mock()
            last = invoke(run=True)
            self.assertEqual([x['status'] for x in last['deliveries']], ['duplicate', 'duplicate'])
            self.assertEqual((last['imported'], len(last['queued'])), (0, 1))
            self.assertEqual(worker.call_args.args[-1], last['queued'])
            if first:
                self.assertEqual(last['queued'], first)
            with closing(sqlite3.connect(self.journal)) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute("SELECT * FROM observations WHERE session=? AND kind='correction'", (sid,)).fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM after_turn_queue WHERE source_session=?',
                                            (sid,)).fetchone()[0], 2)
                if source == 'hermes':
                    config = learning.config_for(self.project)
                    config['excluded_skills'] = ['unrelated']
                    current = learning_history._read_history(
                        {**config, 'history_source': history_sources.HistorySource(source, profile)},
                        [sid], ['one', 'two'])
                    self.assertEqual(len(learning_history._repeated_evidence(config, db, current, ['one', 'two'])), 2)
                    self.assertTrue(learning_history.repeated_bindings_match(config, db, rows))
                    with learning.connection(scope) as local:
                        local.execute("DELETE FROM hermes_replies WHERE session=? AND turn='live-two'", (sid,))
                    self.assertFalse(learning_history.repeated_bindings_match(config, db, rows))

    def test_explicit_corrections_share_proofs_across_modes_and_resume_original_work(self):
        for source in READERS:
            for save_first in (True, False):
                with self.subTest(source=source, save_first=save_first):
                    self._repeated_cycle(source, save_first)

    def test_profile_local_hermes_reply_resolves_only_the_matching_verified_live_turn(self):
        from hashlib import sha256

        profile = self.profiles['hermes']
        config = learning.config_for(self.project, hermes_home=profile)
        with learning.connection(config) as db:
            db.execute("INSERT INTO hermes_replies VALUES ('native','live-1',?)", (sha256(b'reply-id').hexdigest(),))
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                       "VALUES('hermes','native','live-1','assistant',?)", (json.dumps({'example': 'a' * 64}),))
        native = [{'session': 'native', 'turns': [{'id': 'raw', 'assistant_uid': 'reply-id'},
                                                   {'id': 'unrelated', 'assistant_uid': 'other'}]}]
        source = history_sources.HistorySource('hermes', profile)
        history_sources._hermes_receipts(learning.config_for(self.project), source, native)
        verified, unverified = native[0]['turns']
        self.assertEqual((verified['id'], verified['live_turn']), ('raw', 'live-1'))
        self.assertEqual(verified['profile_bindings'], {'example': 'a' * 64})
        self.assertNotIn('live_turn', unverified)

    def test_ambiguous_or_unfinished_requested_turn_fails_before_writing(self):
        with patch(READERS['codex'], side_effect=self.reader):
            self.assertEqual(self.cli('codex', '--session', 'second')[0], 2)
            self.assertEqual(self.cli('codex', turn='missing')[0], 2)
            code, report = self.cli('codex', turn=None)
            self.assertEqual((code, report['status'], report['reason']), (0, 'ineligible', 'no_eligible_turns'))
        with closing(sqlite3.connect(self.journal)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM observations').fetchone()[0], 0)

    def test_history_store_must_be_an_original_read_only_file(self):
        path = self.profiles['opencode'] / 'opencode.db'
        with closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE fixture(id INTEGER)')
        with history_sources.open_history_db(path.parent, path.name) as snapshot:
            with self.assertRaises(sqlite3.OperationalError):
                snapshot.execute('INSERT INTO fixture VALUES(1)')
        other = self.home / 'other'
        other.mkdir()
        (other / path.name).symlink_to(path)
        with self.assertRaises(ValueError), history_sources.open_history_db(other, path.name):
            self.fail('unexpected linked store')
