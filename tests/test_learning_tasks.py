from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plugins/skillcraft/skills/skillcraft'))

from scripts import learning, learning_observations, learning_reflection, learning_task_review, learning_tasks
from scripts.learning_dialogue import record_target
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
        details = json.loads(row['details'])
        self.assertRegex(details.pop('outcome_key'), r'^[0-9a-f]{64}$')
        self.assertEqual({'prompt': 'Convert quarterly inventory to a table', 'answer': '[redacted] Done.',
                          'tools': {'ok': 2, 'unknown': 1}}, details)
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

    def test_distinct_answers_share_one_input_and_exact_copies_do_not_take_slots(self):
        question = 'Give the fraction of 9 accepted items out of 12.'
        for i in range(25):
            self.complete(str(i), question, answer='Done.')
        self.complete('delivered', question, answer='9 / 12 = 75%.', harness='hermes')
        self.complete('independent', 'Give the fraction of 2 accepted items out of 4.', answer='2 / 4 = 50%.')
        item, = self.plan()
        rows = item['rows']
        self.assertEqual([row['turn'] for row in rows], ['0', 'delivered', 'independent'])
        self.assertEqual(len({row['independent'] for row in rows}), 2)
        self.assertNotEqual(learning_reflection._key(rows[0]), learning_reflection._key(rows[1]))
        tasks = learning_task_review.task_evidence(rows)
        self.assertEqual([t.get('same_input_as') for t in tasks], [None, rows[0]['id'], None])
        self.assertNotIn(rows[0]['independent'], json.dumps(tasks))
        examples = [{'id': task['id'], 'input': text, 'result': task['answer'], 'failure': '', 'basis': basis}
                    for task, text, basis in zip(tasks, ['9 accepted', 'out of 12', 'out of 4'],
                                               ['reported', 'delivered', 'delivered'], strict=True)]
        lesson = dict(reason='Auditable fraction', rule='Show both counts', applies_when='Reporting acceptance')
        with self.assertRaisesRegex(ValueError, 'single input'):
            learning_task_review.check_examples(rows, dict(lesson, source_ids=[t['id'] for t in tasks[:2]]), examples[:2])
        for chosen in (examples[1:2], examples[1:]):
            learning_task_review.check_examples(rows, dict(lesson, source_ids=[e['id'] for e in chosen]), chosen)
        learning_tasks.validate(self.db, self.config, rows)
        self.lesson(rows, 'nothing_to_save')
        self.assertEqual(self.plan(), [])

    def test_reconsider_only_fresh_answer_and_retain_the_original_receipt(self):
        self.config['continuous_v1'] = True
        prompt = 'Round 9 of 12 to a whole percent.'
        self.complete('status', prompt, answer='Done.')
        initial, = self.plan()
        self.lesson(initial['rows'], 'nothing_to_save')
        self.complete('replay', prompt, answer='Done.')
        self.assertEqual(self.plan(), [])
        self.complete('result', prompt, answer='9 / 12 = 75%.')
        self.config['automation']['continuous_learning'] = {'reconsider_on_new_evidence': False}
        self.assertEqual(self.plan(), [])
        self.config['automation']['continuous_learning'] = {'reconsider_on_new_evidence': True}
        counts = learning_tasks.plan(self.db, self.config, queue_view=True)
        self.assertEqual((counts['ready_groups'], counts['ready_tasks']), (1, 1))
        focus = ('codex', 'session', 'result')
        item, = learning_tasks.plan(self.db, self.config, focus=focus)
        self.assertTrue(item['requires_continuous'])
        self.assertEqual([r['turn'] for r in item['rows']], ['result', 'status'])
        self.assertEqual(dict(initial['rows'][0]), dict(item['rows'][1]))
        learning_tasks.validate(self.db, self.config, initial['rows'])
        self.lesson(item['rows'], 'nothing_to_save')
        self.assertEqual(self.plan(), [])

    def test_repeated_status_cannot_establish_recurring_success(self):
        for name in ('red', 'green', 'blue'):
            self.complete(name, 'Count the accepted invoices in ' + name, answer='Invoice count: 40.')
        group, = self.plan()
        rows = group['rows']
        lesson = dict(source_ids=[r['id'] for r in rows], reason='Count the invoices',
                      rule='Count only accepted invoices', applies_when='Reporting acceptance')
        examples = [dict(id=r['id'], input=r['turn'], result='40', failure='', basis='reported') for r in rows]
        with self.assertRaisesRegex(learning_task_review.AwaitingRepeat, 'copied'):
            learning_task_review.check_examples(rows, lesson, examples)

    def test_matching_outcomes_do_not_cross_version_or_exclusion_boundaries(self):
        for version in ('early', 'current'):
            self.complete(version, 'Convert the receipt to JSON.', bindings={'inventory': version})
        self.complete('denied', 'Convert the receipt to JSON.', bindings={'another': 'hidden'})
        self.config['excluded_skills'] = ['another']
        one, two = self.plan()
        self.assertEqual([[r['turn'] for r in item['rows']] for item in (one, two)], [['early'], ['current']])

    def test_decisions_distinguish_loaded_versions_without_counting_a_reordered_replay(self):
        question = 'Convert the receipt to JSON.'
        self.complete('early', question, bindings={'inventory': 'a' * 64, 'another': 'b' * 64})
        self.complete('replay', question, bindings={'another': 'b' * 64, 'inventory': 'a' * 64})
        self.complete('current', question, bindings={'inventory': 'a' * 64, 'another': 'c' * 64})
        for order in (None, False, True):
            with self.subTest(order=order):
                groups = learning_tasks.plan(self.db, self.config, recent_first=order)
                self.assertCountEqual([[r['turn'] for r in g['rows']] for g in groups], [['early'], ['current']])
                old, new = (g['rows'][0] for g in groups)
                self.assertEqual(old['independent'], new['independent'])
                self.assertNotEqual(learning_reflection._key(old), learning_reflection._key(new))

    def test_scheduled_fallback_never_pairs_a_checked_transformation_with_a_report(self):
        bound = {'inventory': 'v'}
        self.complete('file', 'List distinct elements.', bindings=bound)
        self.complete('note', 'Format the inventory.', bindings=bound)
        entries = learning_tasks._entries(self.db, self.config)
        for i, entry in enumerate(entries):
            entry['id'] = i
        proof = dict(source='task_file', family='distinct', requirement='Distinct elements',
                     checks=['Distinct elements'], events=['write'])
        entries[0]['details'] = json.dumps(dict(prompt='List distinct elements.', answer='',
                                                native_result=proof, result_only=True))
        groups, waiting = learning_tasks._groups(entries, set(), None, recent_first=False)
        self.assertEqual(waiting, 0)
        self.assertEqual([[e['turn'] for e in group] for group in groups], [['file'], ['note']])

    def test_existing_receipts_keep_their_key_when_a_different_answer_arrives(self):
        question = 'Count outstanding invoices.'
        self.complete('old', question, answer='Completed.')
        saved = self.plan()[0]['rows'][0]
        self.db.execute("UPDATE observations SET details=json_remove(details, '$.outcome_key') WHERE id=?",
                        (saved['id'],))
        old = self.db.execute("SELECT * FROM observations WHERE id=?", (saved['id'],)).fetchone()
        key = learning_reflection._key(old)
        # A completed run or a pending retry is bound to the exact original
        # instructions, including whitespace, across an upgrade.
        original = learning_task_review.instructions([old])
        self.assertEqual(sha256(original.encode()).hexdigest(),
                         '5c990c9cf4423c99a42d2d263143e933d1600074f10221dd2d316ff711dc9677')
        self.complete('new', question, answer='4 of 14 invoices are outstanding.')
        item, = self.plan()
        self.assertIn('same_input_as', learning_task_review.instructions(item['rows']))
        self.assertEqual(len(item['rows']), 2)
        self.assertEqual(dict(item['rows'][0]), dict(old))
        self.assertEqual(learning_reflection._key(item['rows'][0]), key)
        self.assertNotEqual(learning_reflection._key(item['rows'][1]), key)
        learning_tasks.validate(self.db, self.config, item['rows'])

    def test_shared_local_paths_and_links_do_not_group_unrelated_work(self):
        self.complete('one', 'Summarize /reports/archive/inventory/region.csv',
                      answer='See [count](https://reports.example.org/stock)')
        self.complete('two', 'Translate /reports/archive/inventory/notes.txt',
                      answer='See [French](https://reports.example.org/locale)')
        self.assertEqual([['one'], ['two']], [[row['turn'] for row in item['rows']] for item in self.plan()])

    def test_plan_limits_distinct_versions_to_ten_unless_overridden(self):
        for index in range(11):
            self.complete(str(index), f'Convert quarterly inventory to a table: {index}',
                          bindings={'inventory': f'version-{index}'})
        self.config['automation'] = {}
        self.assertEqual(len(self.plan()), 10)
        self.config['automation']['max_candidates_per_batch'] = 3
        self.assertEqual(len(self.plan()), 3)
        self.config['automation']['max_candidates_per_batch'] = 12
        self.assertEqual(len(self.plan()), 11)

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

    def test_native_targets_attach_natural_feedback_without_a_second_queue(self):
        scenarios = (
            ('codex', 'Почему в графике xFlow показываются значения меньше Гбит/с?',
             'Для точек ниже 1 Гбит/с выбраны меньшие единицы.',
             'Так исправь значения на графиках тогда', 'На графиках теперь единая шкала в Гбит/с.'),
            ('opencode', 'Veuillez résumer la note pour toute l’équipe.',
             'Le résumé ne mentionne pas la date de livraison.',
             'Il manque le 12 juin.', 'Le résumé inclut maintenant la livraison le 12 juin.'),
            ('hermes', '表に生産量をまとめてください。', '表ではすべての数値を丸めました。',
             '注記：小数桁を維持。', '元の小数桁を維持した表を作成しました。'),
        )
        self.config['automation']['max_candidates_per_batch'] = 6
        for harness, prompt, answer, annotation, revision in scenarios:
            self.complete('original', prompt, answer=answer, harness=harness)
            self.complete('follow-up', annotation, answer=revision, harness=harness)
            record_target(self.db, harness, 'session', 'original', None)
            record_target(self.db, harness, 'session', 'follow-up', 'original')
            self.assertIsNone(learning_observations.observation_kind(annotation, self.config))
        rows = [row for item in self.plan() for row in item['rows']]
        self.assertEqual(6, len(rows))
        self.assertTrue(all(row['kind'] == 'task' for row in rows))
        for harness, prompt, answer, annotation, revision in scenarios:
            row, = [row for row in rows if row['harness'] == harness and row['turn'] == 'follow-up']
            evidence = learning_reflection._evidence(row)
            self.assertEqual('model_inference', evidence['kind'])
            self.assertEqual([], evidence['verified_expectations'])
            self.assertEqual((annotation, revision), (evidence['request'], evidence['answer']))
            self.assertEqual({'request': prompt, 'answer': answer}, evidence['previous_dialogue'])
            learning_tasks.validate(self.db, self.config, [row])

    def test_explicit_missing_or_nonadjacent_target_does_not_use_journal_fallback(self):
        self.complete('first', 'Explain why one table has empty cells')
        self.complete('unfinished', 'Try an alternative template', answer=None)
        self.complete('second', 'Please explain the relationship')
        self.complete('third', 'Create tomorrow’s menu')
        self.complete('fourth', 'Пересчитай последний столбец')
        record_target(self.db, 'codex', 'session', 'third', None)
        record_target(self.db, 'codex', 'session', 'fourth', 'second')
        self.config['automation']['max_candidates_per_batch'] = 5
        rows = [row for item in self.plan() for row in item['rows']]
        self.assertEqual({'first', 'second', 'third', 'fourth'}, {row['turn'] for row in rows})
        self.assertTrue(all('previous_dialogue' not in learning_reflection._evidence(row) for row in rows))

    def test_old_journal_uses_adjacent_context_without_authority(self):
        self.db.execute('DROP TABLE dialogue_targets')
        self.complete('first', 'Generate a short summary', answer='Token=private-marker. The source is blank.')
        self.complete('second', 'Replace the heading with the actual document title')
        rows = [row for item in self.plan() for row in item['rows']]
        row, = [row for row in rows if row['turn'] == 'second']
        evidence = learning_reflection._evidence(row)
        self.assertEqual('model_inference', evidence['kind'])
        self.assertEqual('[redacted] The source is blank.', evidence['previous_dialogue']['answer'])
        self.assertNotIn('private-marker', row['details'])

    def test_previous_context_is_revalidated_for_holdout_and_scope(self):
        protected = 'Compile the private quarterly audit with test data'
        self.complete('first', protected)
        self.complete('second', 'Keep the quarter labels intact')
        rows = [row for item in self.plan() for row in item['rows']]
        row, = [row for row in rows if row['turn'] == 'second']
        self.assertIn('previous_dialogue', learning_reflection._evidence(row))
        changes = (
            ("INSERT INTO protected_session_cases VALUES('inventory','a','protected',?)",
             (json.dumps({'id': 'reserved', 'prompt': protected}),)),
            ("UPDATE messages SET bindings=? WHERE turn='first' AND role='assistant'", ('{"other":"1"}',)),
            ("UPDATE messages SET session='other' WHERE turn='first'", ()),
        )
        for statement, values in changes:
            with self.subTest(statement=statement):
                self.db.execute('SAVEPOINT changed_dialogue')
                self.db.execute(statement, values)
                with self.assertRaises(ValueError):
                    learning_tasks.validate(self.db, self.config, [row])
                self.db.execute('ROLLBACK TO changed_dialogue')
                self.db.execute('RELEASE changed_dialogue')

    def test_capture_retains_ordinary_target_only_for_completed_context(self):
        with TemporaryDirectory() as root:
            config = {'root': Path(root), 'state': Path(root) / 'state', 'scope': 'home', 'sources': {'sessions'},
                      'fingerprint': 'test', 'skills': {},
                      'automation': {'reflect': True, 'create': True, 'ab_before_apply': False}}
            with (patch.object(learning, 'config_for', return_value=config),
                  patch.object(learning, 'wake'), patch('scripts.learning_batch.due', return_value=False)):
                def capture(turn, role, text, **kwargs):
                    return learning.observe(root, 'codex', 'session', turn, role, text, [], **kwargs)

                self.assertTrue(capture('task', 'user', 'Render speed in a graph', defer_feedback=True))
                self.assertTrue(capture('task', 'assistant', 'The graph mixed units.'))
                self.assertTrue(capture('fix', 'user', 'Use the same unit throughout', target_turn='task',
                                        defer_feedback=True))
                with learning.connection(config) as db:
                    self.assertEqual([], db.execute('SELECT * FROM pending_feedback').fetchall())
                    self.assertEqual(['task'], [row['turn'] for row in learning_tasks._entries(db, config)])
                self.assertTrue(capture('fix', 'assistant', 'All points are now in Gbit/s.'))
            with learning.connection(config) as db:
                row, = [row for item in learning_tasks.plan(db, config) for row in item['rows']
                        if row['turn'] == 'fix']
                self.assertEqual('The graph mixed units.',
                                 learning_reflection._evidence(row)['previous_dialogue']['answer'])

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
        self.config.update(root=Path(__file__).resolve().parents[1], approval={'inventory': {'fixtures': [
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
