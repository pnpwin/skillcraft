from contextlib import nullcontext
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests import test_learning_tasks as fixtures


class SessionRetentionTests(unittest.TestCase):
    plan = fixtures.LearningTasksTests.plan

    def setUp(self):
        self.repository = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        fixtures.LearningTasksTests.setUp(self)
        self.config.update(root=self.repository, state=self.repository, sources={'sessions'},
                           scope='home', activity_v1=False, fingerprint='task-retention-policy')
        self.config['automation'].update(reflect=True, ab_before_apply=False, improve=True)
        for target, options in (
            ('scripts.learning.config_for', {'return_value': self.config}),
            ('scripts.learning.connection', {'side_effect': lambda _: nullcontext(self.db)}),
            ('scripts.learning_home.home_configuration', {'return_value': None}),
            ('scripts.learning_experience.enqueue', {'return_value': None}),
            ('scripts.learning_experience.pending', {'return_value': False}),
            ('scripts.learning_batch.due', {'return_value': False}),
            ('scripts.learning.wake', {}),
        ):
            self.enterContext(patch(target, **options))

    def observe(self, harness, turn, role, text):
        from scripts import learning

        return learning.observe(self.repository, harness, 'session', turn, role, text, [],
                                hermes_home=self.repository if harness == 'hermes' else None,
                                tool_events=[], artifact_snapshot=False)

    def test_complete_text_reaches_review_through_capture_for_each_harness(self):
        from scripts import learning_reflection

        for harness, width in [('codex', 700), ('opencode', 1000), ('hermes', 1300)]:
            prompt = harness + ' Explain the inventory workflow. Include VAT.'
            answer = ('Report contents. ' + 'R' * width)[0:width - 14] + ' Total: 47 EUR'
            self.assertEqual(width, len(answer))
            self.assertTrue(self.observe(harness, harness, 'user', prompt))
            self.assertTrue(self.observe(harness, harness, 'assistant', answer))
        rows = [row for group in self.plan() for row in group['rows']]
        self.assertEqual({'codex', 'opencode', 'hermes'}, {row['harness'] for row in rows})
        for row in rows:
            evidence = learning_reflection._evidence(row)
            self.assertEqual('model_inference', evidence['kind'])
            self.assertTrue(evidence['request'].endswith(' Include VAT.'))
            self.assertTrue(evidence['answer'].endswith(' Total: 47 EUR'))
            self.assertEqual({'codex': 700, 'opencode': 1000, 'hermes': 1300}[row['harness']],
                             len(evidence['answer']))
        self.assertEqual([700] * 3, [r[0] for r in self.db.execute(
            "SELECT length(excerpt) FROM messages WHERE role='assistant'")])

    def test_long_answer_reaches_reflect_without_losing_the_middle_or_end(self):
        target = 'Closing result: 47 EUR. Token=opaque-retention-secret'
        answer = 'Opening context. ' + 'A' * 1700 + ' middle exception ' + 'B' * 1700 + '\n' + target
        self.observe('codex', 'long', 'user', 'Explain a long inventory workflow')
        self.observe('codex', 'long', 'assistant', answer)
        group, = self.plan()
        source, = group['rows']
        row = self.db.execute('SELECT excerpt,complete FROM task_answers').fetchone()
        self.assertEqual(1, row['complete'])
        self.assertEqual(json.loads(source['details'])['answer'], row['excerpt'])
        self.assertIn(' middle exception ', row['excerpt'])
        self.assertIn('Opening context.', row['excerpt'])
        self.assertIn('Closing result: 47 EUR. [redacted]', row['excerpt'])
        self.assertNotIn('opaque-retention-secret', row['excerpt'])
        self.assertFalse(self.observe('codex', 'long', 'assistant', 'A duplicate answer'))
        self.assertEqual(tuple(row), tuple(self.db.execute('SELECT excerpt,complete FROM task_answers').fetchone()))

    def test_full_request_and_answer_reach_both_model_inputs(self):
        from scripts import learning_task_review

        for harness, width in [('codex', 700), ('opencode', 1301), ('hermes', 2700)]:
            request = harness + ' Compare invoices. ' + 'Q' * width + ' Except cancelled invoices.'
            answer = 'Opening. ' + 'R' * 1901 + ' Paid: 47 EUR.'
            self.observe(harness, harness, 'user', request)
            self.observe(harness, harness, 'assistant', answer)
        rows = [r for g in self.plan() for r in g['rows']]
        self.assertEqual(len(rows), 3)
        turns = learning_task_review.task_evidence(rows)
        notes = learning_task_review.review_evidence(rows, dict(rule='x', applies_when='y', reason='z', task_evidence=[]))
        for turn, row in zip(turns, rows, strict=True):
            self.assertTrue(turn['request'].endswith(' Except cancelled invoices.'))
            self.assertEqual(turn['answer'], answer)
            self.assertIn(f"Task {row['id']} request: {turn['request']}", notes)
            self.assertIn(f"Task {row['id']} answer: {answer}", notes)

    def test_full_keys_distinguish_different_tails_and_collapse_retries(self):
        prefix = 'Compare these invoices ' + 'Q' * 1900
        for turn, tail in [('a', 'March'), ('b', 'April'), ('c', 'March')]:
            self.observe('codex', turn, 'user', prefix + ' ' + tail)
            self.observe('codex', turn, 'assistant', 'A complete result.')
        self.assertEqual({'a', 'b'}, {row['turn'] for g in self.plan() for row in g['rows']})

    def test_untrusted_partial_legacy_rows_are_not_reclassified_as_complete(self):
        fixtures.LearningTasksTests.complete(self, 'old', 'A short question', answer='a' * 1700)
        seq, = self.db.execute("SELECT seq FROM messages WHERE role='assistant'").fetchone()
        self.db.execute("INSERT INTO task_answers VALUES(?, 'old truncated preview', 0)", (seq,))
        self.assertEqual([], self.plan())
        self.db.execute('DROP TABLE task_prompts')
        self.assertEqual([], self.plan())
        self.db.execute("UPDATE task_answers SET complete=1,excerpt='A full legacy reply'")
        group, = self.plan()
        self.assertEqual(json.loads(group['rows'][0]['details'])['answer'], 'A full legacy reply')

    def test_still_requires_approved_task_policy(self):
        self.config['automation']['ab_before_apply'] = True
        self.observe('codex', 'prompt', 'user', 'Q' * 1301)
        self.observe('codex', 'prompt', 'assistant', 'A complete result.')
        self.assertEqual([], self.plan())
        self.observe('codex', 'strict', 'user', 'This case uses A/B')
        self.observe('codex', 'strict', 'assistant', 'A' * 900)
        self.config['automation']['ab_before_apply'] = False
        self.assertEqual([], self.plan())

    def test_extended_prompt_protects_holdout_and_redacts_values_past_the_preview(self):
        question = 'Summarize the report. ' + 'Q' * 1830
        self.db.execute('INSERT INTO protected_session_cases VALUES(?,?,?,?)',
                        ('inventory', 'v', 'g', json.dumps({'id': 'case', 'group': 'g',
                         'prompt': 'Do not publish this protected inventory example.'})))
        self.observe('codex', 'blocked', 'user', question + ' Do not publish this protected inventory example.')
        self.observe('codex', 'blocked', 'assistant', 'Ready.')
        self.observe('codex', 'safe', 'user', question + ' Token=opaque-input-secret\nKeep the original dates.')
        self.observe('codex', 'safe', 'assistant', 'Dates preserved.')
        group, = self.plan()
        row, = group['rows']
        self.assertEqual(row['turn'], 'safe')
        self.assertNotIn('opaque-input-secret', row['details'])
        self.assertIn('Keep the original dates.', row['details'])

    def test_abandoned_and_excluded_tasks_discard_staged_prompt(self):
        from scripts import learning

        # The in-memory fixture replaces connection(), but abandonment also
        # checks for the project's journal on disk before opening it.
        (self.repository / 'journal.sqlite').touch()
        for label in ('abandoned', 'excluded'):
            self.observe('codex', label, 'user', 'Describe the incident. ' + 'Q' * 800)
        self.observe('codex', 'abandoned', 'abandoned', '')
        with patch.object(learning, '_excluded_binding', return_value=True):
            self.observe('codex', 'excluded', 'assistant', 'Ready.')
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM task_prompts').fetchone()[0])
        self.assertEqual([], self.plan())

    def test_extended_complete_text_still_checks_holdout_at_the_end(self):
        self.db.execute('INSERT INTO protected_session_cases VALUES(?,?,?,?)',
                        ('inventory', 'a', 'family', json.dumps(
                            {'id': 'reserved', 'prompt': 'Do not publish this protected inventory example.',
                             'group': 'family'})))
        self.observe('codex', 'protected', 'user', 'Draft a quarterly report')
        self.observe('codex', 'protected', 'assistant', 'A' * 1000 +
                     ' Do not publish this protected inventory example.')
        self.observe('codex', 'ordinary', 'user', 'Write an unrelated weather report')
        self.observe('codex', 'ordinary', 'assistant', 'Local forecast is dry.')
        self.assertEqual(['ordinary'], [row['turn'] for group in self.plan() for row in group['rows']])

    def test_missing_completion_does_not_extend_a_prompt(self):
        for harness in ('codex', 'opencode', 'hermes'):
            self.observe(harness, 'unfinished', 'user', 'Explain this finding ' + 'Q' * 900)
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM task_answers').fetchone()[0])

    def test_first_turn_teaching_is_not_an_extended_task(self):
        self.observe('codex', 'teaching', 'user', 'Remember this rule: ' + 'Q' * 900)
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM task_prompts').fetchone()[0])
        self.observe('codex', 'teaching', 'assistant', 'Noted.')
        self.observe('codex', 'short', 'user', 'Remember this rule: keep dates.')
        self.observe('codex', 'short', 'assistant', 'Understood. ' + 'A' * 1700)
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM task_answers').fetchone()[0])
        self.assertEqual([], self.plan())

    def test_submit_does_not_stage_feedback_and_clears_superseded_requests(self):
        from scripts import learning

        self.observe('codex', 'lost', 'user', 'An unfinished question ' + 'Q' * 900)
        self.observe('codex', 'done', 'user', 'A different question ' + 'Q' * 900)
        self.observe('codex', 'done', 'assistant', 'A completed reply.')
        self.db.commit()
        learning.observe(self.repository, 'codex', 'session', 'feedback', 'user',
                         'Remember this rule: ' + 'Q' * 900, [], target_turn='done', artifact_snapshot=False)
        self.assertEqual(1, self.db.execute('SELECT count(*) FROM pending_feedback').fetchone()[0])
        self.assertEqual([('done', None)], [tuple(row) for row in self.db.execute(
            'SELECT turn,pending_since FROM messages JOIN task_prompts USING(seq)')])

    def test_cleanup_of_expired_or_revoked_pending_prompts(self):
        self.observe('opencode', 'expired', 'user', 'Explain ' + 'Q' * 900)
        self.db.execute('UPDATE task_prompts SET pending_since=1')
        self.observe('opencode', 'recent', 'user', 'Verify ' + 'Q' * 900)
        self.assertEqual(1, self.db.execute('SELECT count(*) FROM task_prompts').fetchone()[0])
        self.config['automation'] = None
        self.observe('opencode', 'recent', 'assistant', 'Completed.')
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM task_prompts').fetchone()[0])

    def test_plain_inline_holdout_files_do_not_enter_extended_evidence(self):
        from hashlib import sha256

        files = []
        for name, body in [('report.csv', 'id,amount\n' + '123,456\n' * 180),
                           ('plain.txt', 'ReportKey' * 100),
                           ('mask.csv', 'Token=opaque-input-secret\n' + '123,456\n' * 180),
                           ('rows.json', json.dumps([{'value': n} for n in range(120)]))]:
            (self.repository / name).write_text(body)
            files.append(dict(path=name, sha256=sha256(body.encode()).hexdigest(), split='holdout'))
            self.observe('codex', name, 'user', 'Process the following report: ' + body + ' Use totals.')
            self.observe('codex', name, 'assistant', 'Done.')
            self.observe('codex', name + '-reply', 'user', 'Print this report ' + name)
            self.observe('codex', name + '-reply', 'assistant', 'Here it is.\n' + body + '\nReady.')
        self.config['approval'] = {'inventory': {'fixtures': files}}
        self.observe('codex', 'safe', 'user', 'Separate data ' + 'Q' * 1901)
        self.observe('codex', 'safe', 'assistant', 'Done.')
        self.assertEqual(['safe'], [row['turn'] for group in self.plan() for row in group['rows']])

    def test_check_reserved_text_before_reducing_verified_turn_to_result(self):
        from scripts import learning_tasks

        self.db.execute('INSERT INTO protected_session_cases VALUES(?,?,?,?)',
                        ('invoice', 'v', 'g', json.dumps({'id': 'hidden', 'group': 'g',
                         'prompt': 'Summarize private invoices.', 'trigger_negatives': ['Show archived receipts.']})))
        checked = {}
        for label, request_tail, reply_tail in [('ordinary', '', ''),
                                                 ('protected', 'Summarize private invoices.', ''),
                                                 ('negative', '', 'Show archived receipts.')]:
            self.observe('codex', label, 'user', 'Render a monthly report. ' + 'Q ' * 440 + request_tail)
            self.observe('codex', label, 'assistant', 'Analyzed the report. ' + 'A ' * 780 + reply_tail)
            checked['codex', 'session', label] = dict(
                id=20 + len(checked), source='task_file', requirement='Render a monthly report.',
                topic='inventory', skill=None, version=None, input='item-' + label, family='inventory', checks=['ok'])
        with patch('scripts.learning_task_receipts.checked_tasks', return_value=checked):
            turn, = learning_tasks._entries(self.db, self.config)
            self.assertEqual('ordinary', turn['turn'])
            self.assertTrue(json.loads(turn['details'])['result_only'])

    def test_masked_holdout_matches_extended_text_but_not_a_marker_alone(self):
        positive = 'Summarize monthly orders for sales@example.org'
        negative = 'Read the invoice from https://example.org/a/statement.pdf to answer the question.'
        self.db.execute('INSERT INTO protected_session_cases VALUES(?,?,?,?)',
                        ('invoice', 'v', 'g', json.dumps({'id': 'hidden', 'group': 'g', 'prompt': positive,
                         'trigger_negatives': [negative, 'other@example.org']})))
        for label, request_tail, reply_tail in [('ordinary', 'List orders for support@example.org', ''),
                                                ('positive', positive, ''), ('negative', '', negative)]:
            self.observe('codex', label, 'user', 'Request ' + 'Q ' * 440 + request_tail)
            self.observe('codex', label, 'assistant', 'Answer ' + 'A ' * 780 + reply_tail)
        self.assertEqual(['ordinary'], [r['turn'] for g in self.plan() for r in g['rows']])

    def test_redacted_parameters_do_not_become_verified_instructions(self):
        from scripts import learning_reflection, learning_tasks

        marker = 'ghp_' + 'fixture' * 2
        check = f'Only include rows whose name equals "{marker}".'
        self.observe('codex', 'sensitive', 'user', 'Render a monthly report.')
        self.observe('codex', 'sensitive', 'assistant', 'A completed reply.')
        fact = dict(id=45, topic='inventory', skill=None, version=None, input='key', checks=[check])
        for kind, reader in [('native_result', 'checked_tasks'), ('test_diagnostic', 'checked_diagnostics')]:
            with self.subTest(kind=kind):
                details = json.dumps({'prompt': 'Render a report.', kind: fact})
                material = learning_reflection._evidence(dict(id=1, kind='task', details=details,
                                                              skill=None, version=None))
                self.assertNotIn(marker, json.dumps(material))
                with patch('scripts.learning_task_receipts.' + reader,
                           return_value={('codex', 'session', 'sensitive'): fact}):
                    self.assertEqual([], learning_tasks._entries(self.db, self.config))

    def test_materialized_native_result_keeps_its_original_evidence(self):
        from scripts import learning_tasks

        self.observe('codex', 'existing', 'user', 'Validate the report.')
        self.observe('codex', 'existing', 'assistant', 'Checked. ' + 'A' * 900)
        native = {('codex', 'session', 'existing'): dict(id=45, topic='inventory', skill=None, version=None,
                                                         input='verified-input', family='inventory', checks=['ok'])}
        with patch('scripts.learning_experience_evidence.task_successes', return_value=native):
            self.db.execute('UPDATE task_answers SET complete=0')
            self.plan()
            prior = self.db.execute("SELECT * FROM observations WHERE kind='task'").fetchone()
            self.assertTrue(json.loads(prior['details'])['result_only'])
            self.db.execute('UPDATE task_answers SET complete=1')
            current, = learning_tasks._entries(self.db, self.config)
            self.assertTrue(learning_tasks._same_source(self.db, prior, current))
