import json
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plugins/skillcraft/skills/skillcraft'))

from scripts.learning_automation import parse_automation
from scripts.learning_periodic_schedule import (
    active_batch, ensure_schema, enqueue_completed_turn, mark_handled, mark_running, prepare, status,
)
from scripts.learning_worker import work


class LearningPeriodicScheduleTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.config = {'automation': {
            'periodic_review': {'mode': 'audit', 'interval_days': 7, 'max_skills_per_batch': 3,
                                'harnesses': {'opencode': {'model': 'openai/gpt-test'}}},
        }}
        ensure_schema(self.db)

    def test_parser_defaults_and_requires_explicit_opt_in(self):
        self.assertIsNone(parse_automation({'schema_version': 1}))
        parsed = parse_automation({
            'schema_version': 1, 'selection': 'all',
            'automation': {'periodic_review': {'mode': 'improve'}},
        })
        self.assertEqual({'mode': 'improve', 'interval_days': 7, 'max_skills_per_batch': 3,
                          'harnesses': {}}, parsed['periodic_review'])
        with self.assertRaisesRegex(ValueError, 'periodic_review must be an object'):
            parse_automation({'automation': {'periodic_review': None}})

    def test_parser_validates_periodic_judge_and_optimizer_models(self):
        base = {'schema_version': 1, 'automation': {'periodic_review': {
            'harnesses': {'opencode': {'model': 'openai/gpt-test'}},
        }}}
        invalid_judge = {'schema_version': 1, 'automation': {'periodic_review': {
            'harnesses': {'opencode': {'model': 'openai/gpt-test', 'judge_model': 'not-valid'}},
        }}}
        with self.assertRaises(ValueError):
            parse_automation(invalid_judge)
        invalid_optimizer = {'schema_version': 1, 'automation': {'periodic_review': {
            'optimizer': {'harness': 'opencode', 'model': 'not-valid'},
        }}}
        with self.assertRaises(ValueError):
            parse_automation(invalid_optimizer)
        self.assertEqual('openai/gpt-test', parse_automation(base)['periodic_review']['harnesses']['opencode']['model'])

    def test_due_review_starts_on_first_completed_turn_and_resumes_same_id(self):
        self.assertTrue(enqueue_completed_turn(self.db, self.config, 'codex', 's', 't', now=self.now))
        first = prepare(self.db, self.config, now=self.now + timedelta(seconds=1))
        self.assertGreater(first['id'], 0)
        self.assertEqual('codex', first['source_harness'])
        mark_running(self.db, first['id'], now=self.now)
        resumed = prepare(self.db, self.config, now=self.now + timedelta(days=2))
        self.assertEqual(first['id'], resumed['id'])

    def test_missing_node_keeps_periodic_cohort_without_relaunching_it(self):
        self.config['fingerprint'] = 'unchanged'
        first = prepare(self.db, self.config, now=self.now)
        mark_handled(self.db, first['id'], self.config, {'status': 'opencode_unavailable'}, now=self.now)
        with patch('scripts.scheduler_opencode.snapshot_command', side_effect=RuntimeError):
            self.assertIsNone(prepare(self.db, self.config, now=self.now))
            self.assertEqual('pending', active_batch(self.db)['status'])
        self.assertEqual(first['id'], prepare(self.db, self.config, now=self.now)['id'])

    def test_reapproval_wakes_an_obsolete_runner_wait(self):
        self.config.update(fingerprint='same', approval={'skill': {'datasets': {'train': 'v1'}}})
        first = prepare(self.db, self.config, now=self.now)
        mark_handled(self.db, first['id'], self.config, {'status': 'opencode_unavailable'}, now=self.now)
        with patch('scripts.scheduler_opencode.snapshot_ready', return_value=False):
            self.assertIsNone(prepare(self.db, self.config, now=self.now))
            self.config['approval']['skill']['datasets']['train'] = 'v2'
            self.assertEqual(first['id'], prepare(self.db, self.config, now=self.now)['id'])
            mark_handled(self.db, first['id'], self.config, {'status': 'stale_inputs'}, now=self.now)
            self.assertIsNone(active_batch(self.db))
            self.assertIsNone(prepare(self.db, self.config, now=self.now))
            self.assertGreater(prepare(self.db, self.config, now=self.now + timedelta(days=7))['id'], first['id'])

    def test_handled_batch_advances_separate_deadline_and_new_turn_waits(self):
        enqueue_completed_turn(self.db, self.config, 'opencode', 's', 't', now=self.now)
        first = prepare(self.db, self.config, now=self.now)
        mark_handled(self.db, first['id'], self.config, {
            'status': 'done', 'report_html': '/private/report.html',
            'items': [{'status': 'reviewed_evidence', 'audit': {}, 'verification': {}, 'regressions': [],
                       'ab_calls': 0,
                       'reflect_queue': {'status': 'enqueued', 'enqueued': 2, 'duplicates': 1}}],
        }, now=self.now)
        latest = status(self.db, self.config, now=self.now)
        self.assertEqual(first['id'], latest['last_review']['review_id'])
        self.assertEqual('/private/report.html', latest['last_review']['report_html'])
        self.assertEqual(0, latest['last_review']['quality']['applied'])
        self.assertEqual(0, latest['last_review']['ab_calls'])
        self.assertEqual({'enqueued': 2, 'duplicates': 1, 'by_status': {'enqueued': 1}},
                         latest['last_review']['reflect_queue'])
        self.assertFalse(enqueue_completed_turn(
            self.db, self.config, 'hermes', 's2', 't2', now=self.now + timedelta(days=6, hours=23),
        ))
        self.assertTrue(enqueue_completed_turn(
            self.db, self.config, 'hermes', 's2', 't2', now=self.now + timedelta(days=7),
        ))
        second = prepare(self.db, self.config, now=self.now + timedelta(days=7))
        self.assertGreater(second['id'], first['id'])
        self.assertTrue(status(self.db, self.config, now=self.now + timedelta(days=7))['due'])

    def test_forced_manual_review_preserves_existing_deadline(self):
        manual = prepare(self.db, self.config, force=True, now=self.now)
        self.assertEqual(1, manual['forced'])
        scheduler = self.db.execute('SELECT next_due_at FROM periodic_review_schedule').fetchone()[0]
        mark_handled(self.db, manual['id'], self.config, {'status': 'done'}, now=self.now)
        after = self.db.execute('SELECT next_due_at FROM periodic_review_schedule').fetchone()[0]
        self.assertEqual(scheduler, after)

    def worker_scope(self):
        from scripts.learning import learning_state
        from scripts.learning_scheduler_registry import bind_project, project_identity

        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=home))
        root = home / 'project'
        root.mkdir()
        state = learning_state(root)
        bind_project(root, state, project_identity(root, state=state))
        return root, state

    def test_worker_runs_ordinary_learning_before_periodic_batch(self):
        root, state = self.worker_scope()
        config = {
            'root': root, 'state': state, 'automation_needs_approval': False,
            'activity_v1': None, 'automation': {
                'reflect': False, 'periodic_review': {'mode': 'audit', 'interval_days': 7,
                                                      'max_skills_per_batch': 3, 'harnesses': {}},
            },
        }
        calls = []
        def learning_batch(*args, **kwargs):
            calls.append('learning')
            return {'status': 'done'}
        def periodic_review(*args, **kwargs):
            calls.append('periodic')
            return {'status': 'empty', 'report_html': '/tmp/report.html'}
        from unittest.mock import patch
        with patch('scripts.learning_batch.run_batch', side_effect=learning_batch), \
             patch('scripts.learning_periodic._require_current'), \
             patch('scripts.learning_periodic.run_review', side_effect=periodic_review):
            report = work(config)
        self.assertEqual(['learning', 'periodic'], calls)
        self.assertEqual('done', report['learning']['status'])
        self.assertEqual('empty', report['periodic_review']['status'])

    def test_worker_preserves_learning_result_when_periodic_approval_is_stale(self):
        root, state = self.worker_scope()
        config = {**self.config, 'root': root, 'state': state, 'automation_needs_approval': False}
        from scripts.learning import connection
        from unittest.mock import patch

        with connection(config) as db:
            self.assertTrue(enqueue_completed_turn(db, config, 'codex', 's', 't', now=self.now))
        with (patch('scripts.learning_batch.run_batch', return_value={'status': 'done'}),
              patch('scripts.learning_periodic._require_current', side_effect=ValueError('approval stale')),
              patch('scripts.learning_periodic.run_review') as periodic,
              patch('scripts.learning_worker.wake') as wake):
            self.assertEqual({'status': 'done'}, work(config))
        periodic.assert_not_called()
        wake.assert_not_called()
        with connection(config) as db:
            self.assertEqual('pending', active_batch(db)['status'])

    def test_worker_wakes_and_dispatches_reflect_queued_by_periodic_review(self):
        root, state = self.worker_scope()
        config = {
            'root': root, 'state': state, 'automation_needs_approval': False,
            'activity_v1': True, 'managed_defaults': True, 'automation': {
                'reflect': True, 'improve': True, 'ab_before_apply': False,
                'periodic_review': {'mode': 'improve', 'interval_days': 7,
                                    'max_skills_per_batch': 3, 'harnesses': {}},
            },
        }
        from scripts.learning_after_turn import enqueue_observations
        from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA

        def periodic_review(_config, db, _review_id, **_kwargs):
            db.executescript(OBSERVATION_SCHEMA)
            detail = {'prompt': 'Prepare the meeting action list.', 'review_turn': 'feedback',
                      'answer': 'Keep the unresolved owner in the checklist.'}
            cursor = db.execute(
                "INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,independent,excerpt,details) "
                "VALUES('managed-witness','codex','s','final','correction','meeting-actions','meeting-actions',"
                "'version-hash','family-s','Always preserve the unresolved owner in the checklist.',?)",
                (json.dumps(detail),),
            )
            enqueue_observations(db, [db.execute('SELECT * FROM observations WHERE id=?',
                                                 (cursor.lastrowid,)).fetchone()])
            return {'status': 'done', 'items': [{'status': 'reviewed_evidence', 'ab_calls': 0,
                                                 'reflect_queue': {'status': 'enqueued', 'enqueued': 1,
                                                                   'duplicates': 0}}]}

        batch_calls = []
        def batch(_config, _db, **kwargs):
            batch_calls.append(kwargs)
            return {'status': 'not_due'}

        from unittest.mock import patch
        with patch('scripts.learning_batch.run_batch', side_effect=batch), \
             patch('scripts.learning_periodic._require_current'), \
             patch('scripts.learning_periodic.run_review', side_effect=periodic_review), \
             patch('scripts.learning_worker.wake') as wake:
            first = work(config)
        self.assertIn('periodic_review', first)
        wake.assert_called_once_with(config)
        with patch('scripts.learning_batch.run_batch', side_effect=batch), \
             patch('scripts.learning_periodic._require_current'), \
             patch('scripts.learning_periodic.run_review') as periodic, \
             patch('scripts.learning_worker.wake'):
            work(config)
        self.assertIsNone(periodic.call_args)
        self.assertTrue(any(call.get('after_turn_id') is not None for call in batch_calls))

    def test_manual_worker_run_dispatches_only_periodic_review(self):
        root, state = self.worker_scope()
        config = {
            'root': root, 'state': state, 'automation_needs_approval': False,
            'activity_v1': None, 'automation': {
                'reflect': False, 'periodic_review': {'mode': 'audit', 'interval_days': 7,
                                                      'max_skills_per_batch': 3, 'harnesses': {}},
            },
        }
        calls = []
        from unittest.mock import patch
        with patch('scripts.learning_batch.run_batch', side_effect=lambda *a, **k: calls.append('learning')) as batch, \
             patch('scripts.learning_periodic.run_review', side_effect=lambda *a, **k: calls.append('periodic') or {'status': 'done'}):
            report = work(config, periodic_review_now=True)
        self.assertEqual(['periodic'], calls)
        batch.assert_not_called()
        self.assertEqual('done', report['periodic_review']['status'])

    def test_explicit_reflection_does_not_dispatch_due_periodic_review(self):
        root, state = self.worker_scope()
        config = {
            'root': root, 'state': state, 'automation_needs_approval': False,
            'activity_v1': None, 'automation': {
                'reflect': True, 'periodic_review': {'mode': 'audit', 'interval_days': 7,
                                                     'max_skills_per_batch': 3, 'harnesses': {}},
            },
        }
        from scripts.learning import connection
        with connection(config) as db:
            self.assertTrue(enqueue_completed_turn(db, config, 'codex', 's', 't', now=self.now))
        calls = []
        from unittest.mock import patch
        with patch('scripts.learning_batch.run_batch', side_effect=lambda *a, **k: calls.append('learning') or {'status': 'done'}), \
             patch('scripts.learning_periodic.run_review', side_effect=lambda *a, **k: calls.append('periodic') or {'status': 'done'}):
            work(config, reflect_topic='topic')
        self.assertEqual(['learning'], calls)
        with connection(config) as db:
            self.assertEqual('pending', active_batch(db)['status'])


if __name__ == '__main__':
    unittest.main()
