import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'plugins/skillcraft/skills/skillcraft'))

from scripts.learning import main
from scripts.learning_history import import_history
from scripts.learning_history_repeated import _validate_response


class RepeatedHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / 'state'
        self.state.mkdir()
        self.config = {'root': self.root, 'state': self.state, 'fingerprint': 'approved',
                       'automation_inputs': 'approved', 'automation': {'reflect': True}, 'skills': {}}
        self.sessions = [{'session': 'native-1', 'turns': [
            {'id': 'before', 'user': 'Previous unrelated request.', 'assistant': 'Previous unrelated answer.'},
            {'id': 'one', 'user': 'List actions with their owners and dates.',
             'assistant': 'Alice owns action one, due Monday.'},
            {'id': 'two', 'user': 'Preserve action assignees and due dates.',
             'assistant': 'Bob owns action two, due Friday.'},
        ]}]

    def run_import(self, *, turns=('one', 'two'), model=None, holdout=(), scope=None, **kwargs):
        if model is None:
            model = lambda config, evidence, attempt: []
        with (patch('scripts.learning_history._scope', side_effect=scope or (lambda _: self.config)),
              patch('scripts.learning_history._read_history', return_value=self.sessions),
              patch('scripts.learning_history._holdout_cases', return_value=holdout),
              patch('scripts.learning_worker.project_lock', return_value=nullcontext()),
              patch('scripts.learning_history_repeated.review_repeated', side_effect=model) as review,
              patch('scripts.learning_worker.work_imported_history') as worker):
            result = import_history(self.root, ['native-1'], turn_ids=turns, reflect_repeated=True, **kwargs)
            worker.assert_not_called()
            return result, review

    @staticmethod
    def lessons(config, evidence, attempt):
        assert [(x['turn'], x['request'], x['outcome']) for x in evidence] == [
            ('one', 'List actions with their owners and dates.', 'Alice owns action one, due Monday.'),
            ('two', 'Preserve action assignees and due dates.', 'Bob owns action two, due Friday.'),
        ]
        citations = [{'source_id': x['id'], 'request_quote': x['request'], 'outcome_quote': x['outcome']}
                     for x in evidence]
        return [{'rule': rule, 'applies_when': 'Preparing action lists', 'reason': 'Repeated requests',
                 'evidence': citations} for rule in ('Preserve owners.', 'Preserve dates.')]

    def test_selected_pairs_are_review_only_separate_and_idempotent(self):
        # Import first through the original path, simulating previously reviewed native turns.
        with (patch('scripts.learning_history._scope', return_value=self.config),
              patch('scripts.learning_history._read_history', return_value=self.sessions),
              patch('scripts.learning_history._holdout_cases', return_value=()),
              patch('scripts.learning_worker.project_lock', return_value=nullcontext())):
            import_history(self.root, ['native-1'], turn_ids=('one', 'two'))
        result, review = self.run_import(model=self.lessons)
        self.assertEqual(result['status'], 'done')
        self.assertEqual(len(result['lessons']), 2)
        self.assertEqual({x['rule'] for x in result['lessons']}, {'Preserve owners.', 'Preserve dates.'})
        review.assert_called_once()
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            rows = db.execute('SELECT source_rows, lesson, candidate_id FROM learning_lessons').fetchall()
            self.assertEqual(len(rows), 2)
            for source_rows, lesson, candidate in rows:
                self.assertIsNone(candidate)
                self.assertEqual(len(set(json.loads(source_rows))), 2)
                ids = json.loads(source_rows)
                native = db.execute('SELECT session, turn FROM observations WHERE id IN (?, ?)', ids).fetchall()
                self.assertEqual(set(native), {('native-1', 'one'), ('native-1', 'two')})
                self.assertTrue(json.loads(lesson)['historical_context_review_only'])
        repeated, review = self.run_import(model=self.lessons)
        self.assertEqual(repeated['status'], 'already_reflected')
        review.assert_not_called()
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM learning_lessons').fetchone()[0], 2)

    def test_holdout_blocks_matching_turn_before_model(self):
        result, review = self.run_import(holdout=({'id': 'hidden', 'prompt': 'Preserve action assignees and due dates.'},))
        self.assertEqual(result['status'], 'not_enough_evidence')
        self.assertEqual(result['eligible_turns'], 1)
        review.assert_not_called()

    def test_changed_approval_after_model_does_not_store_lessons(self):
        calls = iter([self.config, self.config, {**self.config, 'automation_inputs': 'changed'}])
        with self.assertRaisesRegex(ValueError, 'approval changed'):
            self.run_import(model=self.lessons, scope=lambda _: next(calls))
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            exists = db.execute("SELECT count(*) FROM sqlite_master WHERE name='learning_lessons'").fetchone()[0]
            if exists:
                self.assertEqual(db.execute('SELECT count(*) FROM learning_lessons').fetchone()[0], 0)

    def test_selection_and_modes_must_be_explicit_and_distinct(self):
        for turns, options in [((), {}), (('one',), {}), (('one', 'one'), {}),
                               (('one', 'two'), {'preview': True}), (('one', 'two'), {'run': True})]:
            with self.subTest(turns=turns, options=options), self.assertRaises(ValueError):
                import_history(self.root, ['native-1'], turn_ids=turns, reflect_repeated=True, **options)

    def test_cli_passes_explicit_mode_and_selected_turns(self):
        with patch('scripts.learning_history.import_history', return_value={}) as imported:
            self.assertEqual(main(['import-history', str(self.root), '--session', 'native-1',
                                   '--turn', 'one', '--turn', 'two', '--reflect-repeated']), 0)
        self.assertTrue(imported.call_args.kwargs['reflect_repeated'])
        self.assertEqual(imported.call_args.kwargs['turn_ids'], ['one', 'two'])

    def test_citations_require_two_distinct_turns_and_their_own_outcomes(self):
        sources = {i: {'request': turn['user'], 'outcome': turn['assistant']}
                   for i, turn in enumerate(self.sessions[0]['turns'][1:], 1)}
        first = {'source_id': 1, 'request_quote': 'their owners', 'outcome_quote': 'Alice owns action one'}
        second = {'source_id': 2, 'request_quote': 'action assignees', 'outcome_quote': 'Bob owns action two'}
        lesson = {'rule': 'Preserve action assignees', 'applies_when': 'Preparing action lists',
                  'reason': 'Repeated requests', 'evidence': [first, first, second]}
        self.assertEqual(_validate_response({'lessons': [lesson]}, sources)[0]['evidence'], [first, second])
        for citations in ([first, first], [first, {**second, 'outcome_quote': first['outcome_quote']}],
                          [first, {**second, 'source_id': 3}]):
            with self.subTest(citations=citations), self.assertRaises(ValueError):
                _validate_response({'lessons': [{**lesson, 'evidence': citations}]}, sources)


if __name__ == '__main__':
    unittest.main()
