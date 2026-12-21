"""Use only synthetic journals and clock readings. No timing signal authorizes work."""
from contextlib import closing
import json
import shutil
import sqlite3
import unittest
from unittest.mock import patch

from scripts import learning, learning_timing as timing
from tests import test_learning_outcome_journal as fixture


class TimingStoreTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.JournalTest()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.config = self.f.config
        self.boot = self.enterContext(patch.object(timing, 'boot_id', return_value='1' * 64))
        self.now = self.enterContext(patch.object(timing, 'now_ms', return_value=100))

    def status(self):
        return self.f.cli('status', str(self.f.project))['request_timing']

    def test_route_columns_share_one_projection_and_remain_optional_for_readers(self):
        from scripts import learning_timing_store as store

        with learning.connection(self.config) as db:
            calls = []
            db.set_trace_callback(calls.append)
            self.assertEqual(store._layout(db), 'ok')
            db.set_trace_callback(None)
            self.assertEqual(sum('LIMIT 0' in sql for sql in calls), 1)
            db.execute('DROP TRIGGER timing_route_removed')
            db.execute('DROP TABLE request_routes')
            self.assertEqual(store._layout(db), 'ok')
            self.assertEqual(store._layout(db, writer=True), 'incomplete')
            db.execute('CREATE TABLE request_routes (seq INTEGER PRIMARY KEY, resource TEXT)')
            self.assertEqual(store._layout(db), 'unsupported')

    def test_missing_expiry_triggers_use_one_probe_and_detect_each_source(self):
        from scripts import learning_timing_store as store

        with learning.connection(self.config) as db:
            for kind in store._SOURCES:
                db.execute(f'DROP TRIGGER IF EXISTS timing_expire_{kind}')
            calls = []
            db.set_trace_callback(calls.append)
            self.assertEqual(store._layout(db), 'ok')
            db.set_trace_callback(None)
            self.assertEqual(sum('FROM request_queue' in sql for sql in calls), 1)
            for kind in store._SOURCES:
                for table, fields in (
                    ('request_queue', '(source,owner,queued_ms) VALUES(?,1,1)'),
                    ('request_timings', "(source,sample) VALUES(?,'{}')"),
                    ('request_inputs', '(source,sample,owner) VALUES(?,1,1)'),
                ):
                    with self.subTest(kind=kind, table=table):
                        db.execute(f'INSERT INTO {table} {fields}', (kind,))
                        self.assertEqual(store._layout(db), 'incomplete')
                        db.execute(f'DELETE FROM {table} WHERE source=?', (kind,))
                        self.assertEqual(store._layout(db), 'ok')
            db.execute("CREATE TABLE IF NOT EXISTS learning_batch_items (id INTEGER PRIMARY KEY)")
            store._expire_with(db, 'item')
            db.execute("INSERT INTO request_queue VALUES('item',1,NULL,1)")
            self.assertEqual(store._layout(db), 'ok')
            db.execute("INSERT INTO request_queue VALUES('after',1,NULL,1)")
            self.assertEqual(store._layout(db), 'incomplete')

    def send(self, role, *, live=True, turns=1, key='a', profile=None, **extra):
        meta = {'client': 'hermes' if profile else 'codex_cli', 'timing': dict(live=live, **extra)}
        if role == 'assistant':
            meta['usage'] = {'input_tokens': 4, 'output_tokens': 2, 'cache_read_tokens': 0, 'cost_usd': 0}
        for i in range(turns):
            result = learning.observe(self.f.project, 'hermes' if profile else 'codex', 's', key,
                                      role, 'An observation.' if role != 'abandoned' else '', [],
                                      hermes_home=profile, capture_facts={'journal': meta})
            if role != 'abandoned':
                self.assertEqual(result, i == 0)

    def test_receipt_window_and_native_stream_have_distinct_clocks_and_lifetimes(self):
        self.send('user', turns=3)
        self.assertEqual(self.status()['pending_foreground'], 1)
        self.now.return_value = 800
        self.send('assistant', turns=3, clock='monotonic', start_ms=90, end_ms=790,
                  fragments_ms=[120, 450, 720], outcome='completed', provider='company-test',
                  model='private-route', prompt='private-prompt', output='private-output', user_id='private-id')
        r = self.status()
        self.assertEqual(r['pending_foreground'], 0)
        self.assertEqual(r['foreground']['count'], 1)
        self.assertEqual(r['foreground']['usage']['cache_read_tokens']['sum'], 0)
        self.assertIsNone(r['foreground']['usage']['cache_write_tokens']['sum'])
        self.assertEqual(r['foreground']['usage']['cost_usd']['sum'], 0)
        self.assertEqual(r['foreground']['metrics']['first_text_latency_ms']['p50'], 30)
        self.assertEqual(r['foreground']['metrics']['capture_duration_ms']['p50'], 700)
        self.assertEqual(r['foreground']['metrics']['duration_ms']['p50'], 700)
        self.assertEqual(r['groups'][0]['client'], 'codex_cli')
        self.assertTrue(r['groups'][0]['resource'])
        with learning.connection(self.config) as db:
            rows = db.execute("SELECT sample FROM request_timings").fetchall()
            self.assertEqual(len(rows), 1)
            for marker in ('company-test', 'private-route', 'private-id', 'private-prompt', 'private-output'):
                self.assertNotIn(marker, rows[0][0] + json.dumps(r))
            db.execute("DELETE FROM messages WHERE role='user'")
            self.assertIsNone(db.execute('SELECT 1 FROM request_timings').fetchone())
        self.assertEqual(self.status()['foreground']['count'], 0)

    def test_recovered_history_and_replayed_receipts_do_not_create_foreground_activity(self):
        self.send('user', live=False)
        self.send('assistant', live=False, clock='wall', start_ms=1, end_ms=2, outcome='completed')
        self.send('user', key='lost')
        self.send('assistant', key='lost', live=False, clock='monotonic', start_ms=1, end_ms=2)
        report = self.status()
        self.assertEqual(report['pending_foreground'], 0)
        self.assertEqual(report['foreground']['count'], 0)
        self.assertEqual(self.f.report()['completed_turns'], 2)

    def test_abandonment_error_clock_reset_and_incomplete_wall_clock(self):
        self.send('user', key='cancel')
        self.now.return_value = 410
        self.send('abandoned', key='cancel', clock='wall', start_ms=10, end_ms=130, outcome='cancelled')
        self.send('user', key='error')
        self.boot.return_value = '2' * 64
        self.now.return_value = 1000
        self.send('abandoned', key='error', clock='monotonic', start_ms=1, end_ms=50, outcome='error')
        self.send('user', key='open')
        self.send('assistant', key='open', clock='wall', start_ms=500)
        r = self.status()['foreground']
        self.assertEqual(r['outcomes'], {'cancelled': 1, 'error': 1, 'completed': 1})
        self.assertEqual(r['metrics']['duration_ms']['known'], 1)
        self.assertEqual(r['metrics']['duration_ms']['p50'], 120)
        self.assertEqual(r['metrics']['capture_duration_ms']['known'], 2)

    def test_profile_sync_transfers_one_receipt_with_no_new_activity_and_expires_it(self):
        home = self.f.profile('local')
        self.send('user', profile=home)
        self.now.return_value = 310
        self.send('assistant', profile=home, clock='monotonic', start_ms=105, end_ms=300,
                  outcome='completed', provider='route', model='local')
        self.now.return_value = 2000
        for automatic in (False, True, True):
            learning.import_hermes(self.f.project, home, completed_session='s', automatic=automatic)
        r = self.status()
        self.assertEqual(r['foreground']['count'], 1)
        self.assertEqual(r['pending_foreground'], 0)
        self.assertEqual(r['foreground']['metrics']['capture_duration_ms']['p50'], 210)
        self.assertEqual(r['foreground']['metrics']['duration_ms']['p50'], 195)
        clone = self.f.home / 'clone'
        shutil.copytree(home, clone)
        self.assertEqual(learning.import_hermes(self.f.project, clone)['reason'], 'duplicate_profile')
        with learning.connection(learning.config_for(self.f.project, hermes_home=home)) as db:
            db.execute('DELETE FROM messages')
        learning.import_hermes(self.f.project, home, completed_session='s', automatic=True)
        self.assertEqual(self.status()['foreground']['count'], 0)

    def test_existing_outcome_journal_rehearses_even_when_it_only_holds_profile_links(self):
        from scripts import learning_journal_schema as schema, learning_timing_store as store
        from scripts.learning_observations import SCHEMA

        if self.f.path.is_file():
            self.f.path.rename(self.f.path.with_suffix('.fresh'))
        with closing(sqlite3.connect(self.f.path)) as db:
            db.executescript(learning.SCHEMA + SCHEMA)
            for statement in schema._SCHEMA:
                db.execute(statement)
            db.execute("INSERT INTO outcome_schema VALUES(1,1,'local',0)")
            db.execute("INSERT INTO outcome_mirrors VALUES('scope','profile','owner')")
            db.commit()
        original = store._install

        def faulty(db, count):
            original(db, count)
            db.execute('DELETE FROM outcome_mirrors')

        with patch.object(store, '_install', side_effect=faulty), self.assertRaises(sqlite3.DatabaseError):
            with learning.connection(self.config):
                pass
        with closing(sqlite3.connect(self.f.path)) as db:
            self.assertFalse(store._exists(db))
            self.assertEqual(db.execute('SELECT owner FROM outcome_mirrors').fetchone()[0], 'owner')
        with patch.object(schema, '_rehearse', wraps=schema._rehearse) as backup:
            for _ in range(2):
                with learning.connection(self.config) as db:
                    self.assertTrue(store._exists(db))
                    self.assertEqual(db.execute('SELECT owner FROM outcome_mirrors').fetchone()[0], 'owner')
            backup.assert_called_once()

    def test_pause_between_admission_and_completion_clears_the_receipt_without_measuring(self):
        self.send('user')
        self.send('user', key='lost')
        self.f.policy['automation']['continuous_learning']['track_reuse_after_patch'] = False
        self.f.enable()
        self.send('assistant')
        self.send('abandoned', key='lost')
        self.f.policy['automation']['continuous_learning']['track_reuse_after_patch'] = True
        self.f.enable()
        self.assertEqual(self.status()['pending_foreground'], 0)
        self.assertEqual(self.status()['foreground']['count'], 0)

    def test_unavailable_boot_cannot_establish_a_pending_count(self):
        self.boot.return_value = None
        self.send('user')
        self.assertIsNone(self.status()['pending_foreground'])
        self.send('assistant', clock='wall', start_ms=100, end_ms=160)
        data = self.status()['foreground']
        self.assertEqual(data['metrics']['duration_ms']['p50'], 60)
        self.assertIsNone(data['metrics']['capture_duration_ms']['p50'])

    def test_flooring_an_admission_cannot_clip_a_later_event_to_one_tick_too_early(self):
        from scripts import learning_timing_store as store

        # A local anchor in the first tick can contain a Python sample of
        # 10.9 ms. An event at 1.8 on that clock can then be at 12.4 in Python.
        raw = {'clock': 'wall', 'start_ms': 100, 'end_ms': 102, 'fragments_ms': [101],
               'delivery': {'start_ms': 0, 'end_ms': 1, 'fragments_ms': [1],
                            'anchor_before_ms': 0, 'anchor_after_ms': 0}}
        bounded = store._delivery(10, 16, raw)
        self.assertEqual(bounded['end_ms'] + bounded['uncertainty_ms'], 12)
        self.assertEqual(store._read_delivery(bounded, 10, 16), bounded)
        self.assertIsNone(timing._delivery_pair(bounded, {'start_ms': 11, 'end_ms': 13})[0])

    def test_v1_link_repairs_preserve_only_samples_with_retained_sources(self):
        for turn in ('removed', 'retained'):
            self.send('user', key=turn)
            self.send('assistant', key=turn)
        with closing(sqlite3.connect(self.f.path)) as db:
            db.execute('DROP TRIGGER timing_attempt_removed')
            db.execute("DELETE FROM messages WHERE turn='removed'")
            self.assertEqual(db.execute('SELECT COUNT(*) FROM request_timings').fetchone()[0], 2)
            db.commit()
        self.assertEqual(self.status()['foreground']['count'], 1)
        with learning.connection(self.config) as db:
            db.execute("DELETE FROM messages WHERE turn='retained'")
            self.assertFalse(db.execute('SELECT 1 FROM request_timings').fetchone())

    def test_a_missing_timing_table_cannot_block_deletion_even_when_capture_is_paused(self):
        self.send('user')
        self.send('assistant')
        with closing(sqlite3.connect(self.f.path)) as db:
            db.execute('DROP TABLE request_timings')
        with learning.connection({**self.config, 'continuous_disabled': True}) as db:
            db.execute("DELETE FROM messages WHERE turn='a'")
            self.assertFalse(db.execute('SELECT 1 FROM outcome_attempts').fetchone())
        self.assertEqual(self.status()['foreground']['count'], 0)

    def test_unknown_partial_layout_without_version_is_left_alone(self):
        self.send('user')
        self.send('assistant')
        with closing(sqlite3.connect(self.f.path)) as db:
            db.execute('DROP TABLE request_schema')
        self.send('user', key='new')
        self.send('assistant', key='new')
        self.assertEqual(self.f.report()['completed_turns'], 2)
        self.assertEqual(self.status(), {'status': 'unsupported_schema'})
        with closing(sqlite3.connect(self.f.path)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='request_schema'").fetchone())
            self.assertEqual(db.execute('SELECT COUNT(*) FROM request_timings').fetchone()[0], 1)

    def test_invalid_unicode_in_a_sample_never_obstructs_primary_hermes_import_or_status(self):
        home = self.f.profile('local-unicode')
        self.send('user', profile=home)
        self.send('assistant', profile=home)
        with learning.connection(learning.config_for(self.f.project, hermes_home=home)) as db:
            db.execute("INSERT INTO model_steps VALUES ('hermes','s','a',2)")
            db.execute("UPDATE request_timings SET sample=CAST(X'80' AS TEXT)")
        for _ in range(2):
            learning.import_hermes(self.f.project, home, completed_session='s', automatic=True)
        self.assertEqual(self.f.report()['completed_turns'], 1)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT SUM(steps) FROM model_steps').fetchone()[0], 2)
        self.send('user')
        self.send('assistant')
        with learning.connection(self.config) as db:
            db.execute("UPDATE request_timings SET sample=CAST(X'80' AS TEXT)")
        self.assertEqual(self.status()['foreground']['count'], 0)
        self.assertEqual(self.f.report()['completed_turns'], 2)

    def test_newer_or_unversioned_measurements_do_not_block_primary_capture(self):
        self.send('user')
        self.send('assistant')
        for index, sql in enumerate(('UPDATE request_schema SET version=2', 'DELETE FROM request_schema')):
            with closing(sqlite3.connect(self.f.path)) as db:
                db.execute(sql)
                db.commit()
            self.send('user', key=str(index))
            self.send('assistant', key=str(index))
            self.assertEqual(self.f.report()['completed_turns'], index + 2)
            self.assertEqual(self.status(), {'status': 'unsupported_schema'})
            with closing(sqlite3.connect(self.f.path)) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM request_timings').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM request_starts').fetchone()[0], 0)

    def test_read_only_reimport_expires_only_mirrors_whose_source_table_disappeared(self):
        homes = [self.f.profile('lost'), self.f.profile('kept')]
        for home in homes:
            self.send('user', profile=home)
            self.send('assistant', profile=home)
            learning.import_hermes(self.f.project, home)
        self.assertEqual(self.status()['foreground']['count'], 2)
        source = learning.config_for(self.f.project, hermes_home=homes[0])
        with learning.connection(source) as db:
            db.execute("DROP TABLE request_timings")
        for _ in range(2):
            learning.import_hermes(self.f.project, homes[0])
            self.assertEqual(self.f.report()['completed_turns'], 2)
            self.assertEqual(self.status()['foreground']['count'], 1)

    def test_paused_mirror_only_expires_existing_keys_when_source_measurements_disappear(self):
        original = learning.config_for
        for at_source in (True, False):
            for drop_table in (True, False):
                with self.subTest(at_source=at_source, drop_table=drop_table):
                    before = self.status()['foreground']['count']
                    profile = self.f.profile(f'paused-{at_source}-{drop_table}')
                    self.send('user', profile=profile)
                    self.send('assistant', profile=profile)
                    learning.import_hermes(self.f.project, profile)
                    self.assertEqual(self.status()['foreground']['count'], before + 1)
                    self.send('user', key='new', profile=profile)
                    self.send('assistant', key='new', profile=profile)

                    def paused(*args, **kwargs):
                        config = original(*args, **kwargs)
                        if bool(kwargs.get('hermes_home')) == at_source:
                            return {**config, 'continuous_disabled': True}
                        return config

                    with patch.object(learning, 'config_for', side_effect=paused):
                        learning.import_hermes(self.f.project, profile)
                    self.assertEqual(self.status()['foreground']['count'], before + 1)
                    source = original(self.f.project, hermes_home=profile)
                    with learning.connection(source) as db:
                        db.execute('DROP TABLE request_timings' if drop_table else 'DELETE FROM request_timings')
                    with patch.object(learning, 'config_for', side_effect=paused):
                        learning.import_hermes(self.f.project, profile)
                    self.assertEqual(self.status()['foreground']['count'], before)

    def test_incompatible_source_telemetry_does_not_block_hermes_mirrors_or_step_import(self):
        for index, change in enumerate(('DROP TABLE request_timings',
                                        'ALTER TABLE request_timings RENAME COLUMN sample TO unknown',
                                        'UPDATE request_schema SET version=2')):
            home = self.f.profile(f'profile-{index}')
            self.send('user', profile=home)
            self.send('assistant', profile=home)
            config = learning.config_for(self.f.project, hermes_home=home)
            with learning.connection(config) as db:
                db.execute("INSERT INTO model_steps VALUES ('hermes','s','a',2)")
                db.execute(change)
            for _ in range(2):
                learning.import_hermes(self.f.project, home, completed_session='s', automatic=True)
            self.assertEqual(self.f.report()['completed_turns'], index + 1)
            with learning.connection(self.config) as db:
                self.assertEqual(db.execute('SELECT SUM(steps) FROM model_steps').fetchone()[0], 2 * (index + 1))
            self.assertEqual(self.status()['foreground']['count'], 0)

    def test_disabled_tracking_preserves_previous_data_without_collecting_more(self):
        self.send('user')
        self.send('assistant')
        self.f.policy['automation']['continuous_learning']['track_reuse_after_patch'] = False
        self.f.enable()
        self.send('user', key='later')
        self.send('assistant', key='later', clock='wall', start_ms=10, end_ms=30)
        self.assertEqual(self.status()['status'], 'disabled')
        with closing(sqlite3.connect(self.f.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM request_timings').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM request_starts').fetchone()[0], 0)
