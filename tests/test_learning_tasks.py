from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'plugins/skillcraft/skills/skillcraft'))

from scripts import learning, learning_observations, learning_reflection, learning_tasks
from scripts.learning_home import SCHEMA as HOME_SCHEMA


class LearningTasksTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript(learning.SCHEMA + learning_observations.SCHEMA + learning_reflection.SCHEMA)
        self.config = {'skills': {'inventory': {}, 'another': {}}, 'automation': {'max_candidates_per_batch': 3}}

    def complete(self, turn, prompt, *, answer='The task result is ready.', bindings=None, tools=(), harness='codex'):
        bindings = {} if bindings is None else bindings
        self.db.execute('INSERT INTO messages(harness,session,turn,role,bindings,case_key,excerpt) '
                        "VALUES(?,?,?,'user','{}',?,?)",
                        (harness, 'session', turn, learning.prompt_key(prompt),
                         learning_observations.retained_text(prompt)))
        if answer is None:
            return
        self.db.execute('INSERT INTO messages(harness,session,turn,role,bindings,excerpt) '
                        "VALUES(?,?,?,'assistant',?,?)",
                        (harness, 'session', turn, json.dumps(bindings), learning_observations.retained_text(answer)))
        learning_observations.save_completed_turn(self.db, harness, 'session', turn, answer, bindings, list(tools))

    def plan(self):
        return learning_tasks.plan(self.db, self.config)

    def lesson(self, rows, status):
        ids = [row['id'] for row in rows]
        self.db.execute("INSERT INTO learning_lessons VALUES(?,1,'topic','[]',?,?,NULL)",
                        (json.dumps(ids), json.dumps(ids), json.dumps({'status': status})))

    def test_completed_turn_materializes_once_with_bounded_sanitized_evidence(self):
        self.complete('task', 'Convert quarterly inventory to a table', answer='Token=opaque-value. Done.',
                      bindings={'inventory': 'version-a'}, tools=[
                          {'id': 'first', 'tool': 'shell', 'status': 'ok', 'native_command': 'something private'},
                          {'id': 'second', 'tool': 'shell', 'status': 'invalid'},
                          {'id': 'third', 'tool': 'shell', 'status': 'ok'},
                      ])
        self.db.commit()
        first, = self.plan()
        again, = self.plan()
        row, = first['rows']
        self.assertEqual('inventory', first['topic'])
        self.assertEqual('reflect', first['operation'])
        self.assertEqual('observations', first['source_table'])
        self.assertEqual(first['name'], again['name'])
        self.assertEqual(row['id'], again['rows'][0]['id'])
        self.assertEqual(('task', 'inventory', 'version-a', ''), tuple(
            row[name] for name in ('kind', 'skill', 'version', 'excerpt')))
        self.assertEqual('prompt:' + learning.prompt_key('Convert quarterly inventory to a table'), row['independent'])
        self.assertEqual({'prompt': 'Convert quarterly inventory to a table', 'answer': '[redacted] Done.',
                          'tools': {'ok': 2, 'unknown': 1}}, json.loads(row['details']))
        learning_tasks.validate(self.db, self.config, [row])
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM observations WHERE kind='task'").fetchone()[0])

    def test_retention_limit_does_not_authorize_an_incomplete_outcome(self):
        self.complete('task', 'Convert long input', answer='a' * 699 + ' trailing words')
        self.complete('limit', 'Convert full input', answer='x' * 700)
        self.complete('prompt', 'p' * 700)
        self.assertEqual([], self.plan())
        self.complete('complete', 'Convert shorter input', answer='a' * 699)
        item, = self.plan()
        row, = item['rows']
        self.assertEqual('a' * 699, json.loads(row['details'])['answer'])
        learning_tasks.validate(self.db, self.config, [row])

    def test_rejected_binding_does_not_consume_a_later_eligible_request(self):
        self.complete('blocked', 'Export the quarterly report', bindings={'foreign': '1'})
        self.complete('eligible', 'Export the quarterly report')
        item, = self.plan()
        self.assertEqual(['eligible'], [row['turn'] for row in item['rows']])

    def test_related_different_wordings_can_pair_with_skipped_example(self):
        self.complete('first', 'Audit the SkillCraft catalog across three workspaces',
                      answer='The empty diff means no candidate met the publication requirements.')
        first, = self.plan()
        self.lesson(first['rows'], 'nothing_to_save')
        self.complete('replay', 'AUDIT THE SKILLCRAFT CATALOG ACROSS THREE WORKSPACES!',
                      answer='Different answer on the same input.')
        self.assertEqual([], self.plan())
        self.complete('second', 'Which candidate from the repeated reflector can be released?',
                      answer='SkillCraft produced an empty diff because the gates blocked the update.')
        self.complete('unrelated', 'Write a rhyming poem about elephants',
                      answer='An elephant walked through the catalog of memory in a cloud.')
        related, unrelated = self.plan()
        self.assertEqual(['second', 'first'], [row['turn'] for row in related['rows']])
        self.assertEqual(['unrelated'], [row['turn'] for row in unrelated['rows']])
        self.lesson(related['rows'], 'nothing_to_save')
        self.assertEqual(['unrelated'], [row['turn'] for item in self.plan() for row in item['rows']])

    def test_shared_local_paths_and_links_do_not_group_unrelated_work(self):
        self.complete('one', 'Summarize /reports/archive/inventory/region.csv',
                      answer='See [count](https://reports.example.org/stock)')
        self.complete('two', 'Translate /reports/archive/inventory/notes.txt',
                      answer='See [French](https://reports.example.org/locale)')
        self.assertEqual([['one'], ['two']], [[row['turn'] for row in item['rows']] for item in self.plan()])

    def test_grouping_is_bounded_and_requires_similar_request_and_same_binding(self):
        for index in range(learning_reflection.MAX_TURNS + 1):
            self.complete(str(index), f'Convert quarterly inventory to a table: {index}',
                          bindings={'inventory': 'version-a'})
        self.complete('unrelated', 'Write a rhyming poem about elephants', bindings={'inventory': 'version-a'})
        self.complete('version-b', 'Convert quarterly inventory to a table: different',
                      bindings={'inventory': 'version-b'})
        self.config['automation']['max_candidates_per_batch'] = 4
        groups = [item['rows'] for item in self.plan()]
        self.assertEqual(list(range(learning_reflection.MAX_TURNS)), [int(row['turn']) for row in groups[0]])
        self.assertEqual([[str(learning_reflection.MAX_TURNS)], ['unrelated'], ['version-b']],
                         [[row['turn'] for row in rows] for rows in groups[1:]])

    def test_only_cited_rows_are_consumed_and_skipped_example_requires_fresh_context(self):
        for name in ('first', 'second', 'third'):
            self.complete(name, f'Convert quarterly inventory to a table: {name}')
        first, = self.plan()
        self.lesson(first['rows'][:2], 'applied')
        remaining, = self.plan()
        self.assertEqual(['third'], [row['turn'] for row in remaining['rows']])
        self.lesson(remaining['rows'], 'nothing_to_save')
        self.assertEqual([], self.plan())
        self.complete('unrelated', 'Write a rhyming poem about elephants')
        self.complete('fourth', 'Convert quarterly inventory to a table: fourth')
        self.assertEqual([['unrelated'], ['fourth', 'third']],
                         [[row['turn'] for row in item['rows']] for item in self.plan()])

    def test_excludes_replays_strong_signals_archives_and_foreign_or_incomplete_sources(self):
        self.config['excluded_skills'] = ['another']
        self.complete('task', 'Convert inventory to CSV')
        self.complete('replay', 'CONVERT inventory to CSV!')
        self.complete('unfinished', 'Import CSV rows', answer=None)
        self.complete('empty', 'A blank result', answer=' ')
        self.complete('multiplex', 'Ambiguous turn', bindings={'inventory': 'a', 'another': 'b'})
        self.complete('excluded', 'Excluded turn', bindings={'another': 'b'})
        self.complete('foreign-skill', 'Foreign skill turn', bindings={'foreign': 'b'})
        self.complete('foreign-harness', 'Foreign harness turn', harness='foreign')
        self.complete('foreign-scope', 'Foreign scope turn')
        self.complete('home-routed', 'Home routed turn')
        self.complete('home-review', 'Home review turn')
        self.complete('bound-evidence', 'Bound evidence turn')
        self.complete('archive', 'Archived turn')
        self.complete('verified', 'Verified turn')
        self.complete('feedback', 'Feedback turn')
        self.complete('repair', 'Repairing turn')
        self.complete('pending', 'Pending feedback turn')
        self.complete('inconsistent', 'Inconsistent turn')
        for statement in HOME_SCHEMA[:2]:
            self.db.execute(statement)
        self.db.execute("INSERT INTO home_lesson_routes VALUES "
                        "('route','codex','session','home-review','home-routed','{}',NULL,'pending',NULL)")
        learning.record(self.db, 'verified-bound', 'inventory', 'a', 'session', 'codex', 'session',
                        'bound-evidence', 'bound-evidence', None, 'success', 'confirmed')

        self.db.execute("INSERT INTO home_skill_reads VALUES('codex','session','foreign-scope','{}')")
        for turn, kind, details in (
            ('archive', 'historical_context', {'history_import': True}),
            ('verified', 'success', {'proof': {'provenance': 'native'}}),
            ('feedback', 'correction', {'review_turn': 'repair'}),
        ):
            learning_observations.write_observation(self.db, 'codex', 'session', turn, turn, kind, turn, turn,
                                                    details=details)
        self.db.execute("INSERT INTO pending_feedback VALUES('codex','session','future','pending','error')")
        self.db.execute("UPDATE messages SET excerpt='Other answer' WHERE turn='inconsistent' AND role='assistant'")
        self.assertEqual([['task']], [[row['turn'] for row in item['rows']] for item in self.plan()])

    def test_holdout_blocks_request_answer_and_case_tag(self):
        self.db.execute('INSERT INTO protected_session_cases VALUES(?,?,?,?)', ('inventory', 'a', 'family', json.dumps(
            {'id': 'reserved', 'prompt': 'Convert confidential audit data to the protected format',
             'group': 'family', 'trigger_negatives': ['Protected example from the negative dataset']})))
        self.complete('prompt', 'Convert confidential audit data to the protected format')
        self.complete('answer', 'Show an example', answer='Try: Protected example from the negative dataset')
        self.complete('tag', 'A classified evaluation task [skillcraft-case:reserved]')
        self.complete('task', 'Draft a harmless release note')
        self.assertEqual([['task']], [[row['turn'] for row in item['rows']] for item in self.plan()])

    def test_holdout_fixture_copies_excluded_even_without_native_proof(self):
        self.config['automation']['max_candidates_per_batch'] = 6
        fixture = '[{"account":142,"report":"held out"}]'
        self.complete('prompt-copy', fixture)
        self.complete('answer-copy', 'Produce a quarterly report', answer=fixture)
        self.complete('code-copy', 'Show a report', answer='Done\n```json\n' + fixture + '\n```')
        self.complete('longer-fence', 'List owners', answer='Done\n```json\n' + fixture + '\n````')
        self.complete('open-fence', 'List accounts', answer='Done\n~~~json\n' + fixture)
        self.complete('safe', 'Show a separate report', answer='Done\n~~~json\n[{"account":143}]\n~~~')
        rows = [item['rows'] for item in self.plan()]
        self.assertTrue(rows)
        self.config.update(root=ROOT, approval={'inventory': {'fixtures': [
            {'split': 'holdout', 'path': 'private.json', 'sha256': sha256(fixture.encode()).hexdigest()}]}})
        self.assertEqual(['safe'], [row['turn'] for item in self.plan() for row in item['rows']])
        for group in rows:
            if all(row['turn'] == 'safe' for row in group):
                continue
            with self.assertRaises(ValueError):
                learning_tasks.validate(self.db, self.config, group)

    def test_validate_rechecks_late_holdout_feedback_binding_and_materialized_detail(self):
        self.complete('task', 'Convert quarterly inventory to a table', bindings={'inventory': 'a'})
        item, = self.plan()
        rows = item['rows']
        learning_tasks.validate(self.db, self.config, rows)
        changes = (
            ("INSERT INTO pending_feedback VALUES('codex','session','later','task','error')", ()),
            ("INSERT INTO protected_session_cases VALUES('inventory','a','protected',?)",
             (json.dumps({'id': 'reserved', 'prompt': 'Convert quarterly inventory to a table'}),)),
            ("UPDATE messages SET bindings=? WHERE turn='task' AND role='assistant'", ('{"inventory":"b"}',)),
            ("UPDATE observations SET details='{}' WHERE kind='task'", ()),
            ("UPDATE observed_turns SET answer='Changed answer' WHERE turn='task'", ()),
            ("DELETE FROM messages WHERE turn='task' AND role='assistant'", ()),
        )
        for statement, values in changes:
            with self.subTest(statement=statement):
                self.db.execute('SAVEPOINT changed')
                self.db.execute(statement, values)
                with self.assertRaises(ValueError):
                    learning_tasks.validate(self.db, self.config, rows)
                self.db.execute('ROLLBACK TO changed')
                self.db.execute('RELEASE changed')


if __name__ == '__main__':
    unittest.main()
