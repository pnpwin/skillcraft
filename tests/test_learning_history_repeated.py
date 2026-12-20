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
            worker.return_value = []
            result = import_history(self.root, ['native-1'], turn_ids=turns, reflect_repeated=True, **kwargs)
            if result.get('lesson_links') and not all(
                    link.get('outcome', {}).get('status') == 'blocked' for link in result['lesson_links']):
                self.assertTrue(worker.called)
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
        self.assertEqual(len(result['lesson_links']), 2)
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            rows = db.execute('SELECT id,topic,source_rows,lesson,candidate_id FROM learning_lessons').fetchall()
            self.assertEqual(len(rows), 2)
            queue_rows = db.execute("SELECT witness,topic,row_ids FROM after_turn_queue "
                                    "WHERE witness LIKE 'repeated-history:%'").fetchall()
            self.assertEqual(len(queue_rows), 2)
            by_witness = {row[0]: row for row in queue_rows}
            for lesson_id, topic, source_rows, lesson, candidate in rows:
                self.assertIsNone(candidate)
                self.assertEqual(len(set(json.loads(source_rows))), 2)
                ids = json.loads(source_rows)
                native = db.execute('SELECT session, turn FROM observations WHERE id IN (?, ?)', ids).fetchall()
                self.assertEqual(set(native), {('native-1', 'one'), ('native-1', 'two')})
                self.assertTrue(json.loads(lesson)['historical_context_review_only'])
                queued = by_witness[f'repeated-history:{lesson_id}']
                self.assertEqual(queued[1], topic)
                self.assertEqual(json.loads(queued[2]), ids)
        repeated, review = self.run_import(model=self.lessons)
        self.assertEqual(repeated['status'], 'already_reflected')
        review.assert_not_called()
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM learning_lessons').fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM after_turn_queue "
                                        "WHERE witness LIKE 'repeated-history:%'").fetchone()[0], 2)

    def test_exact_repeated_owner_rule_uses_pr45_corrections(self):
        self.sessions[0]['turns'][1]['user'] = ('Remember: For all future sessions, always preserve the complete '
                                               'owner and due date.')
        self.sessions[0]['turns'][2]['user'] = self.sessions[0]['turns'][1]['user']

        def exact_rule(config, evidence, attempt):
            citations = [{'source_id': x['id'], 'request_quote': x['request'], 'outcome_quote': x['outcome']}
                         for x in evidence]
            return [{'rule': evidence[0]['request'], 'applies_when': 'Preparing action lists',
                     'reason': 'Repeated exact owner instruction', 'evidence': citations}]

        # A normal history import may already have the canonical correction
        # rows, with an intentionally empty answer for standalone rules.
        with (patch('scripts.learning_history._scope', return_value=self.config),
              patch('scripts.learning_history._read_history', return_value=self.sessions),
              patch('scripts.learning_history._holdout_cases', return_value=()),
              patch('scripts.learning_worker.project_lock', return_value=nullcontext())):
            import_history(self.root, ['native-1'], turn_ids=('one', 'two'))
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            original_ids = {row[0] for row in db.execute("SELECT id FROM observations WHERE kind='correction'")}
        with patch('scripts.learning_history._history_binding_map', return_value={'sample-skill': 'a' * 64}):
            result, review = self.run_import(model=exact_rule)
        self.assertEqual(len(result['lessons']), 1)
        lesson = result['lessons'][0]
        self.assertFalse(lesson['historical_context_review_only'])
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT source_rows FROM learning_lessons WHERE id=?', (lesson['lesson_id'],)).fetchone()
            source_ids = json.loads(row['source_rows'])
            sources = db.execute('SELECT id,kind,session,turn,skill,version,details FROM observations '
                                 'WHERE id IN (SELECT value FROM json_each(?))',
                                 (json.dumps(source_ids),)).fetchall()
            self.assertEqual({source['kind'] for source in sources}, {'correction'})
            for source in sources:
                details = json.loads(source['details'])
                self.assertTrue(details['history_import'])
                self.assertFalse(details['historical_context'])
                self.assertEqual(details['review_turn'], source['turn'])
                self.assertEqual(source['kind'], 'correction')
                self.assertEqual((source['skill'], source['version']), ('sample-skill', 'a' * 64))
                self.assertEqual(details['answer'], '')
                self.assertIn(source['id'], original_ids)
            queue = db.execute("SELECT witness,topic,row_ids FROM after_turn_queue "
                                "WHERE witness LIKE 'repeated-history:%'").fetchone()
            self.assertEqual(queue['witness'], f"repeated-history:{lesson['lesson_id']}")
            self.assertEqual(queue['topic'], lesson['topic'])
            self.assertEqual(json.loads(queue['row_ids']), source_ids)

    def test_cached_result_rebuilds_missing_queue_without_reextracting(self):
        first, _ = self.run_import(model=self.lessons)
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            db.execute('DELETE FROM after_turn_queue')
            db.commit()
        cached, review = self.run_import(model=self.lessons)
        self.assertEqual(cached['status'], 'already_reflected')
        review.assert_not_called()
        self.assertEqual([x['seed_lesson_id'] for x in cached['lesson_links']],
                         [x['lesson_id'] for x in first['lessons']])
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM after_turn_queue "
                                        "WHERE witness LIKE 'repeated-history:%'").fetchone()[0], 2)

    def test_mixed_owner_and_context_cohort_never_writes_correction(self):
        self.sessions[0]['turns'][1]['user'] = ('Remember: For all future sessions, always preserve the '
                                               'complete owner and due date.')

        def mixed(config, evidence, attempt):
            citations = [{'source_id': x['id'], 'request_quote': x['request'], 'outcome_quote': x['outcome']}
                         for x in evidence]
            return [{'rule': 'Preserve action details.', 'applies_when': 'Preparing action lists',
                     'reason': 'Repeated requests', 'evidence': citations}]

        with patch('scripts.learning_history._history_binding_map', return_value={'sample-skill': 'a' * 64}):
            result, _ = self.run_import(model=mixed)
        self.assertTrue(result['lessons'][0]['historical_context_review_only'])
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM observations WHERE kind='correction'").fetchone()[0], 0)
            ids = json.loads(db.execute('SELECT source_rows FROM learning_lessons').fetchone()[0])
            kinds = {row[0] for row in db.execute('SELECT kind FROM observations '
                                                  'WHERE id IN (SELECT value FROM json_each(?))',
                                                  (json.dumps(ids),))}
            self.assertEqual(kinds, {'historical_repeated_source'})

    def test_saved_history_bindings_remain_exclusion_filter_compatible(self):
        self.sessions[0]['history_profile'] = 'selected'
        config = {**self.config, 'excluded_skills': ['another-skill']}
        with patch('scripts.learning_history._history_binding_map', return_value={'sample-skill': 'a' * 64}):
            result, _ = self.run_import(model=self.lessons, scope=lambda _: config)
        self.assertEqual(len(result['lessons']), 2)
        from scripts.learning_reflection import _without_excluded
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            db.row_factory = sqlite3.Row
            ids = json.loads(db.execute('SELECT source_rows FROM learning_lessons LIMIT 1').fetchone()[0])
            rows = db.execute('SELECT * FROM observations WHERE id IN (SELECT value FROM json_each(?))',
                              (json.dumps(ids),)).fetchall()
            for row in rows:
                self.assertEqual(json.loads(row['details'])['history_bindings'], ['sample-skill'])
            self.assertEqual(len(_without_excluded(db, rows, {'another-skill'})), len(rows))

    def test_multiple_native_bindings_preserve_context_under_unrelated_exclusions(self):
        self.sessions[0]['history_profile'] = 'selected'
        from scripts.learning import SCHEMA
        from scripts.learning_reflection import _without_excluded

        config = {**self.config, 'excluded_skills': ['excluded-skill']}
        binding_map = {'sample-skill': 'a' * 64, 'another-skill': 'b' * 64}
        instruction = 'Remember: For all future sessions, always preserve source dates.'
        for turn in self.sessions[0]['turns'][1:]:
            turn['user'] = instruction

        def exact_rule(_config, evidence, _attempt):
            return [{'rule': instruction, 'applies_when': 'Preparing action lists',
                     'reason': 'Repeated exact owner instruction', 'evidence': [
                         {'source_id': x['id'], 'request_quote': x['request'], 'outcome_quote': x['outcome']}
                         for x in evidence]}]

        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db, db:
            db.executescript(SCHEMA)
            db.executemany("INSERT INTO messages(harness,session,turn,role,bindings) "
                           "VALUES('codex','native-1',?,'assistant',?)",
                           [(turn, json.dumps(binding_map)) for turn in ('one', 'two')])
            db.execute("INSERT INTO history_message_profiles SELECT seq, 'selected' FROM messages")

        result, _ = self.run_import(model=exact_rule, scope=lambda _: config)
        self.assertEqual(result['eligible_turns'], 2)
        lesson, = result['lessons']
        self.assertTrue(lesson['historical_context_review_only'])
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute('SELECT * FROM observations WHERE id IN (SELECT value FROM json_each(?))',
                              (json.dumps(lesson['source_ids']),)).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(db.execute("SELECT count(*) FROM observations WHERE kind='correction'").fetchone()[0], 0)
            for row in rows:
                self.assertEqual(json.loads(row['details'])['history_bindings'], sorted(binding_map))
            self.assertEqual(_without_excluded(db, rows, {'excluded-skill'}), rows)
            self.assertEqual(_without_excluded(db, rows, {'another-skill'}), [])

        invalid_sources = (
            '{}',
            '{',
            json.dumps({**binding_map, 'excluded-skill': 'c' * 64}),
            json.dumps({**binding_map, 'another-skill': 'invalid-digest'}),
            json.dumps({**binding_map, ' ': 'c' * 64}),
            json.dumps({**binding_map, 'invalid/name': 'c' * 64}),
        )
        for stored_bindings in invalid_sources:
            with self.subTest(stored_bindings=stored_bindings):
                with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db, db:
                    db.execute("UPDATE messages SET bindings=? WHERE turn='two'", (stored_bindings,))
                report, review = self.run_import(model=exact_rule, scope=lambda _: config)
                self.assertEqual(report['eligible_turns'], 1)
                self.assertEqual(report['status'], 'not_enough_evidence')
                review.assert_not_called()

    def test_cached_explicit_queue_blocks_when_native_binding_proof_disappears(self):
        self.sessions[0]['turns'][1]['user'] = ('Remember: For all future sessions, always preserve the '
                                               'complete owner and due date.')
        self.sessions[0]['turns'][2]['user'] = self.sessions[0]['turns'][1]['user']

        def exact_rule(config, evidence, attempt):
            citations = [{'source_id': x['id'], 'request_quote': x['request'], 'outcome_quote': x['outcome']}
                         for x in evidence]
            return [{'rule': evidence[0]['request'], 'applies_when': 'Preparing action lists',
                     'reason': 'Repeated exact owner instruction', 'evidence': citations}]

        with patch('scripts.learning_history._history_binding_map', return_value={'sample-skill': 'a' * 64}):
            first, _ = self.run_import(model=exact_rule)
        ids = first['lessons'][0]['source_ids']
        cached, review = self.run_import(model=exact_rule)
        self.assertEqual(cached['status'], 'already_reflected')
        review.assert_not_called()
        self.assertEqual(cached['lesson_links'][0]['outcome']['status'], 'blocked')
        self.assertEqual(cached['lesson_links'][0]['queue_status'], 'pending')
        again, review = self.run_import(model=exact_rule)
        self.assertEqual(again['lesson_links'][0]['outcome']['status'], 'blocked')
        review.assert_not_called()
        with closing(sqlite3.connect(self.state / 'journal.sqlite')) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM after_turn_queue "
                                        "WHERE witness LIKE 'repeated-history:%'").fetchone()[0], 1)
            saved = db.execute('SELECT source_rows,lesson FROM learning_lessons').fetchone()
            self.assertEqual(json.loads(saved[0]), ids)
            saved_lesson = json.loads(saved[1])
            self.assertFalse(saved_lesson['historical_context_review_only'])
            self.assertTrue(saved_lesson['queue_blocked_reason'])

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
