import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'plugins/skillcraft/skills/skillcraft'
sys.path.insert(0, str(SCRIPTS))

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

    def test_handled_batch_advances_separate_deadline_and_new_turn_waits(self):
        enqueue_completed_turn(self.db, self.config, 'opencode', 's', 't', now=self.now)
        first = prepare(self.db, self.config, now=self.now)
        mark_handled(self.db, first['id'], self.config, {
            'status': 'done', 'report_html': '/private/report.html',
            'items': [{'status': 'applied', 'audit': {'opencode': {'complete': True}},
                       'verification': {'opencode': {}}, 'regressions': []}],
        }, now=self.now)
        latest = status(self.db, self.config, now=self.now)
        self.assertEqual(first['id'], latest['last_review']['review_id'])
        self.assertEqual('/private/report.html', latest['last_review']['report_html'])
        self.assertEqual(1, latest['last_review']['quality']['applied'])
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

    def test_worker_runs_ordinary_learning_before_periodic_batch(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        state = Path(temporary.name) / 'journal'
        root = state.parent / 'project'
        root.mkdir()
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
             patch('scripts.learning_periodic.run_review', side_effect=periodic_review):
            report = work(config)
        self.assertEqual(['learning', 'periodic'], calls)
        self.assertEqual('done', report['learning']['status'])
        self.assertEqual('empty', report['periodic_review']['status'])

    def test_manual_worker_run_dispatches_only_periodic_review(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        state = Path(temporary.name) / 'journal'
        root = state.parent / 'project'
        root.mkdir()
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
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        state = Path(temporary.name) / 'journal'
        root = state.parent / 'project'
        root.mkdir()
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
