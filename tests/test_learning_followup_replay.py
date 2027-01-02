"""The scheduled follow-up route. All installed runners and usage records here are synthetic."""
from hashlib import sha256
import json
import os
import time
from unittest.mock import patch

from scripts import learning, learning_assessment, learning_dispatch, learning_followup
from scripts import learning_followup_results as results, learning_followup_scoring as scoring
from scripts import learning_worker, runtime
from scripts.harness import model_ref
from scripts.utils import write_json
from tests.test_learning_followup import FollowupFixture
from tests.test_learning_followup_samples import ANSWER, REQUEST, SampleFixture


class ReplayFixture(SampleFixture):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.answers = {'without_skill': 'wrong order', 'previous_skill': 'missing label',
                        'published': 'in order'}
        self.grades = {'wrong order': 'fail', 'missing label': 'fail', 'in order': 'pass'}
        self.modify = lambda run, reply, folder: None
        self.enterContext(patch.object(runtime, 'run_model', side_effect=self.respond))

    def scheduled(self, **kw):
        return FollowupFixture.assess(self, **kw)

    def respond(self, prompt, folder, model, **options):
        runtime.require_model_consent()
        harness = options['harness']
        data = json.loads(prompt.splitlines()[-1])
        self.assertNotIn(ANSWER, prompt)
        self.assertEqual(options['mode'], 'judge')
        self.assertTrue(options['text_only'])
        self.assertFalse(options['retry_transient'])
        self.assertEqual(options['skill_id'], 'ledger')
        self.assertFalse(any(options.get(k) for k in ('files', 'profile', 'skill', 'attach', 'preparation')))
        self.assertEqual(options['isolated_judge'], 'answers' in data)
        if 'answers' in data:
            self.assertEqual(set(data), {'request', 'answers'})
            self.assertNotIn('Use labels', prompt)
            self.assertNotIn('Report the total', prompt)
            self.assertNotIn('ledger', prompt)
            reply = {label: self.grades[v] for label, v in data['answers'].items()}
            arm = 'judge'
        else:
            self.assertEqual(set(data), {'request', 'instructions'})
            text = data['instructions']
            arm = ('without_skill' if text is None else 'published' if 'Use labels' in text else 'previous_skill')
            reply = {'answer': self.answers[arm]}
        self.assertEqual(set(options['output_schema']['required']), set(reply))
        self.calls.append((arm, folder, model, data, options['timeout']))
        sid = str(len(self.calls))
        run = {'harness': harness, 'model': model_ref(model, harness), 'runner_hash': 'a' * 64,
               'profile': {'controlled': True}, 'status': 'completed', 'thread_id': sid, 'session_id': sid,
               'environment': {'controlled': True, 'background': [], 'plugins': [], 'server_version': 'one',
                               'candidate': None, 'isolated_dynamic_tools': True, 'configuration_fingerprint': 'b' * 64}}
        if harness == 'hermes':
            run['response_models'] = ['synthetic-served']
        folder.mkdir(parents=True)
        write_json(folder / 'usage.json', {'executor': {'total_tokens': 10, 'cost': 0.125}})
        self.modify(run, reply, folder)
        raw = json.dumps(reply).encode()
        (folder / 'response.txt').write_bytes(raw)
        run.setdefault('evidence_hashes', {'response.txt': sha256(raw).hexdigest()})
        return run

    def prepare(self, **kwargs):
        self.open_window(**kwargs)
        self.send('one')


class ChoiceTests(ReplayFixture):
    def series(self, signs, *, new=False):
        self.open_window(new=new)
        with patch.object(results, 'time') as clock:
            clock.time.return_value = time.time()
            for i, marks in enumerate(signs):
                clock.time.return_value += 90000
                for arm, mark in zip(('published', 'without_skill', 'previous_skill'), marks):
                    self.grades[self.answers[arm]] = {'+': 'pass', '-': 'fail', '?': 'unknown'}[mark]
                self.send(f'day{i}', f'Sort these values: {500 + i}, {11 + i}, {165 + i}.',
                          answer=f'{11 + i}, {165 + i}, {500 + i}')
                report = self.scheduled()
                self.assertEqual(report['matched_tasks'], i + 1)
        return report

    def choice(self, expected, reason=None):
        with learning.connection(self.config) as db:
            db.execute('PRAGMA query_only=ON')
            report = learning_assessment.current_assessment(db, self.config)['followup_comparisons']
        self.assertIn('decisions', report)
        item, = report['decisions']
        self.assertEqual(item['choice'], expected, item)
        self.assertEqual(item['action'], 'none')
        self.assertEqual(item['discovery'], 'not_measured')
        self.assertIsNone(item['net_savings'])
        if reason:
            self.assertEqual(item['reason'], reason)
        return item

    def test_disjoint_pairs_remain_visible_without_a_decision(self):
        report = self.series(['+-?', '+?-'])
        self.assertEqual([x['wins'] for x in report['comparisons'][0]['comparisons']], [1, 1])
        self.assertEqual(self.choice('abstain', 'incomplete_comparison')['complete_tasks'], 0)

    def test_joint_coverage_counts_comparisons_between_both_controls(self):
        self.series(['--+'] * 7)
        winner = self.choice('previous_skill')
        self.assertEqual(winner['complete_tasks'], 7)
        self.assertEqual(winner['publication_id'], self.window['publication_id'])
        self.assertEqual(winner['previous_version'], self.window['previous_version'])
        self.assertEqual(winner['groups'][0]['error_bound'], 6 / 128)
        self.assertEqual(len(self.calls), 28)
        self.manifest.write_text('The owner edited this skill.')
        stale = self.choice('abstain', 'stale_publication')
        self.assertEqual(stale['groups'][0]['leader'], 'previous_skill')
        self.assertEqual(len(self.calls), 28)
        self.assertEqual(self.manifest.read_text(), 'The owner edited this skill.')

    def test_new_skill_can_lose_to_no_skill_and_reapproval_cannot_reuse_the_result(self):
        self.series(['-+'] * 6, new=True)
        self.assertIsNone(self.choice('without_skill')['previous_version'])
        self.enable()
        self.assertFalse(self.status().get('decisions'))
        self.assertEqual(len(self.calls), 18)

    def test_confirmed_correction_vetoes_a_published_win(self):
        report = self.series(['+--'] * 7)
        self.assertIn('decisions', report)
        self.assertEqual(report['decisions'][0]['choice'], 'published')
        self.assertEqual(self.choice('published')['groups'][0]['weakest_wins'], 7)
        self.send('day0', 'Correction: the last two values were reversed.', turn='reply',
                  target='first', start=None, answer='I corrected the order.')
        self.choice('abstain', 'observed_regression')
        self.assertEqual(len(self.calls), 28)

    def test_late_hermes_correction_uses_the_original_attempt_time(self):
        from tests import test_learning_followup_samples as samples

        profile = samples.ProfileSampleTests.enroll(self)
        self.series(['+--'] * 7)
        opened = self.window['opened_ms']
        for session, start, choice in [('past', opened - 50, 'published'),
                                       ('current', time.time_ns() // 1_000_000, 'abstain')]:
            key = self.project, 'hermes', session, 'first'
            learning.observe(*key, 'user', f'Sort these values: {session}, red, ivory.', [],
                             hermes_home=profile, defer_feedback=True)
            facts = dict(client='hermes', reads=self.inventory, fresh_session_ms=opened - 100,
                         started_at_ms=start, finished_at_ms=start + 1)
            learning.observe(*key, 'assistant', f'red, ivory, {session}', self.inventory, hermes_home=profile,
                             capture_facts={'journal': facts})
            self.send(session, 'Correction: the first two labels belong in reverse order.', turn='reply',
                      target='first', start=None, client='hermes', profile=profile, answer='Done.')
            learning.import_hermes(self.project, profile, completed_session=session, automatic=True)
            with learning.connection(self.config) as db:
                self.assertTrue(db.execute("""SELECT 1 FROM outcome_attempts a
                    JOIN outcome_events e ON a.id=e.attempt WHERE a.origin='hermes_mirror'
                    AND a.started_at_ms=? AND e.origin='feedback' AND e.status='correction'""", (start,)).fetchone())
            self.choice(choice, 'observed_regression' if choice == 'abstain' else 'consistent_wins')
        self.assertEqual(len(self.calls), 28)

    def test_a_loss_cannot_be_removed_to_start_a_new_winning_series(self):
        self.series(['-++'] + ['+--'] * 7)
        self.choice('abstain', 'conflicting_results')
        with learning.connection(self.config) as db:
            db.execute('DELETE FROM outcome_attempts WHERE user_seq=(SELECT min(user_seq) FROM outcome_attempts)')
        self.assertEqual(self.status()['matched_tasks'], 7)
        self.choice('abstain', 'incomplete_history')

    def test_separate_series_cannot_pool_wins_or_reuse_an_input(self):
        self.series(['+--'] * 7)
        with learning.connection(self.config) as db:
            db.execute("UPDATE outcome_attempts SET client='codex_desktop' WHERE user_seq<7")
        result = self.choice('abstain', 'insufficient_evidence')
        self.assertEqual(len(result['groups']), 2)
        with learning.connection(self.config) as db:
            db.execute("UPDATE outcome_attempts SET client='codex_cli'")
            db.execute("UPDATE followup_samples SET prompt_key=(SELECT min(prompt_key) FROM followup_samples)")
        self.choice('abstain', 'dependent_inputs')

    def check_inputs(self, prompts, *, copies=False, answer='Completed'):
        """One synthetic budget window per arrival. Check the cumulative cost after every task."""
        self.open_window()
        with patch.object(results, 'time') as clock:
            clock.time.return_value = time.time()
            for i, prompt in enumerate(prompts):
                clock.time.return_value += 90000
                self.send(f'day{i}', prompt, answer=answer)
                report = self.scheduled()
                expected = 1 if copies else i + 1
                self.assertEqual(report['matched_tasks'], expected, prompt)
                self.assertEqual(len(self.calls), 4 * expected, prompt)
        return report

    def test_wrapped_requests_do_not_earn_extra_wins_or_spend_calls(self):
        prefixes = ('Please ', 'Now ', '', 'Please just ', 'Также ', 'Kindly ', 'Also ')
        report = self.check_inputs([p + 'Sort these values: 42, 16, 8.' for p in prefixes],
                                   copies=True, answer='8, 16, 42')
        self.assertEqual(sum(report['exclusions'].values()), 6)
        self.assertEqual(self.choice('abstain', 'insufficient_evidence')['groups'][0]['weakest_wins'], 1)
        self.assertEqual(self.entered(), [])

    def test_wrappers_and_trailing_comments_are_not_new_inputs(self):
        request = 'Sort numbers: 3, 1, 2'
        texts = [f"Format the answer to this request: '{request}'",
                 f'Return the answer to: “{request}”', f'Return the answer to: {request}. Thanks!',
                 request + '. Thank you!', request + '. Much appreciated!']
        self.check_inputs(texts, copies=True, answer='1, 2, 3')

    def test_two_different_comments_cannot_supply_a_second_win(self):
        self.check_inputs(['Sort these values: 42, 16, 8. Thanks!', 'Sort these values: 42, 16, 8. Much appreciated!'],
                          copies=True, answer='8, 16, 42')

    def test_punctuation_in_the_data_can_change_the_task(self):
        self.check_inputs(['Sort values: -42, 16, 8.', 'Please sort values: 42, 16, 8.',
                           'Sort values: 8.5, 16, 42.', 'Kindly sort values: 8, 5, 16, 42.',
                           'Sort a list. Use these values: 2, 3.', 'Sort a list. Use these values: 2, 4.'])

    def test_decimal_commas_do_not_merge_independent_trials(self):
        task = 'Sort numbers using a decimal comma and semicolons between numbers: '
        self.check_inputs([task + '7,5; 1,2', 'Please ' + task + '7;5;1;2',
                           *(task + f'{24 + i}; {12 + i}' for i in range(5))])
        choice = self.choice('published', 'consistent_wins')
        self.assertEqual(choice['groups'][0]['weakest_wins'], 7)
        self.assertEqual(self.entered(), [])

    def test_decimal_comma_is_data_in_either_language(self):
        self.check_inputs(['Sort numbers with commas as decimal separators: -2,5; 1',
                           'Please sort numbers with commas as decimal separators: -2;5;1',
                           'Отсортируй числа с десятичной запятой: 7,5; 1,2',
                           'Пожалуйста, отсортируй числа с десятичной запятой: 7;5;1;2',
                           'Sort numbers, the decimal separator is a comma: 3,5; 2',
                           'Kindly sort numbers, the decimal separator is a comma: 3;5;2',
                           'Отсортируй числа, десятичный разделитель — запятая: 4,1; 0',
                           'Прошу отсортируй числа, десятичный разделитель — запятая: 4;1;0'])

    def test_reformatting_decimal_numbers_is_still_one_trial(self):
        task = 'Sort numbers using a decimal comma: '
        self.check_inputs([task + '7,5; 1,2', 'Please ' + task + '7,5;1,2.',
                           'Kindly ' + task + '7,5 1,2', 'Now ' + task + '7,5, 1,2'], copies=True)

    def test_ordinary_numeric_separators_are_still_equivalent(self):
        self.check_inputs(['Sort numbers: 7,5,1,2', 'Please sort numbers: 7;5;1;2',
                           'Kindly sort numbers: 7 5 1 2'], copies=True)

    def test_negated_decimal_commas_do_not_create_more_trials(self):
        task = 'Sort numbers without decimal commas: '
        self.check_inputs([task + '7,5,1,2', 'Please ' + task + '7, 5, 1, 2'], copies=True)

    def test_negated_decimal_commas_in_russian_keep_list_separators(self):
        task = 'Отсортируй числа без десятичной запятой: '
        self.check_inputs([task + '7,5; 1,2', 'Пожалуйста, ' + task + '7;5;1;2'], copies=True)

    def test_rounding_instruction_does_not_change_the_decimal_mark(self):
        task = 'Sort numbers using a decimal comma and do not round: '
        self.check_inputs([task + '7,5; 1,2', 'Please ' + task + '7;5;1;2',
                           'Отсортируй числа с десятичной запятой без округления: 4,2; 3',
                           'Пожалуйста, отсортируй числа с десятичной запятой без округления: 4;2;3'])

    def test_an_excluded_format_is_not_a_decimal_declaration(self):
        task = 'Sort integers using commas instead of decimal commas: '
        self.check_inputs([task + '7,5,1,2', 'Please ' + task + '7;5;1;2'], copies=True)

    def test_prohibited_decimal_commas_do_not_enable_decimal_parsing(self):
        task = 'Sort integers. Decimal commas are prohibited: '
        self.check_inputs([task + '7,5,1,2', 'Please ' + task + '7, 5, 1, 2'], copies=True)

    def test_a_withdrawn_format_cannot_give_a_copy_another_vote(self):
        task = 'Sort numbers using a decimal comma, but use a decimal point instead: '
        self.check_inputs([task + '7,5; 1,2', 'Please ' + task + '7;5;1;2'], copies=True)

    def test_a_ban_after_the_format_name_is_not_a_declaration(self):
        task = 'Sort integers. Using a decimal comma is prohibited: '
        self.check_inputs([task + '7,5; 1,2', 'Please ' + task + '7, 5, 1, 2'], copies=True)

    def test_repeated_commas_in_one_item_are_list_separators(self):
        task = 'Sort numbers using a decimal comma: '
        self.check_inputs([task + '7,5,1,2', 'Please ' + task + '7, 5, 1, 2'], copies=True)

    def test_a_rejected_alternative_does_not_declare_a_decimal_mark(self):
        task = 'Sort numbers rather than using decimal commas: '
        self.check_inputs([task + '7,5; 1,2', 'Please ' + task + '7;5;1;2'], copies=True)

    def test_a_final_separator_does_not_split_decimals(self):
        task = 'Sort numbers using a decimal comma: '
        self.check_inputs([task + '7,5; 1,2;', 'Please ' + task + '7;5;1;2;'])

    def test_a_final_separator_does_not_add_a_vote(self):
        task = 'Sort numbers using a decimal comma: '
        self.check_inputs([task + '7,5; 1,2;', 'Please ' + task + '7,5; 1,2',
                           'Kindly ' + task + '7,5, 1,2,'], copies=True)

    def test_a_thank_you_after_a_separator_does_not_add_a_vote(self):
        task = 'Sort numbers using a decimal comma: '
        self.check_inputs([task + '7,5; 1,2', 'Please ' + task + '7,5; 1,2; Thanks!',
                           'Kindly ' + task + '7,5, 1,2, спасибо.'], copies=True)

    def test_nonbreaking_spaces_after_a_separator_do_not_add_a_vote(self):
        task = 'Sort numbers using a decimal comma: '
        self.check_inputs([task + '7,5; 1,2; !', 'Please ' + task + '7,5; 1,2;\u00a0!',
                           'Kindly ' + task + '7,5;\u202f1,2;'], copies=True)

    def test_one_unavailable_original_has_no_bound(self):
        self.series(['+--'])
        with learning.connection(self.config) as db:
            db.execute("UPDATE messages SET excerpt=NULL WHERE role='user'")
        group, = self.choice('abstain', 'dependent_inputs')['groups']
        self.assertNotIn('error_bound', group)
        self.assertEqual(self.status()['matched_tasks'], 1)
        self.assertEqual(len(self.calls), 4)

    def test_same_word_key_does_not_replace_the_original_data(self):
        self.series(['+--', '+--'])
        with learning.connection(self.config) as db:
            db.execute("UPDATE messages SET excerpt='Sort these values: -500, 11, 165.' "
                       "WHERE role='user' AND session='day0'")
        self.choice('abstain', 'dependent_inputs')
        self.assertEqual(len(self.calls), 8)

    def test_status_rechecks_earlier_profile_after_reading_another(self):
        from scripts import learning_followup_hermes as hermes
        from tests.test_learning_followup_samples import ProfileSampleTests

        self.rules['harnesses'] = {'hermes': {'model': 'synthetic:test'}}
        self.enable()
        profiles = [ProfileSampleTests.enroll(self, name) for name in ('first', 'second')]
        self.open_window()
        with patch.object(results, 'time') as clock:
            clock.time.return_value = time.time()
            for i, profile in enumerate(profiles):
                clock.time.return_value += 90000
                self.send('same', f'Sort these values: {42 + i}, 8.', answer=f'8, {42 + i}',
                          client='hermes', profile=profile)
                ProfileSampleTests.sync(self, profile)
                self.scheduled()
        self.choice('abstain', 'insufficient_evidence')
        stamp, seen = hermes._stamp, []

        def withdraw(scope, config):
            seen.append(scope['task_profile'])
            if len(set(seen)) == 2 and seen[-1] == seen[0]:
                return None
            return stamp(scope, config)

        with patch.object(hermes, '_stamp', side_effect=withdraw):
            self.choice('abstain', 'dependent_inputs')
        self.assertEqual(set(seen), set(profiles))
        self.assertEqual(len(self.calls), 8)

    def test_shared_sentence_or_json_field_is_not_a_complete_copy(self):
        self.check_inputs(['Translate: Hello. Today is Friday.', 'Translate: Hello. Today is Monday.',
                           'Sort these items: 1. Apple 2. Book', 'Sort these items: 1. Orange 2. Book',
                           'Count fields: {"a":1, "list":[3,4]}', 'Count fields: {"a":2, "list":[3,4]}'])

    def test_one_text_task_with_different_closings_cannot_choose_a_winner(self):
        endings = ('Thanks!', 'Much appreciated!', 'Cheers!', 'Please help!', 'All good!', 'Many thanks!', 'Take care!')
        self.check_inputs(['Sort fruits: pear, apple. ' + s for s in endings], copies=True, answer='apple, pear')
        self.assertEqual(self.choice('abstain', 'insufficient_evidence')['complete_tasks'], 1)

    def test_wrapper_does_not_need_an_extra_colon_before_a_quoted_task(self):
        self.check_inputs(['Sort numbers: 3, 1, 2', 'Return the answer to “Sort numbers: 3, 1, 2”',
                           'Please return the answer to this task: “Sort numbers: 3, 1, 2”',
                           'Please do the following sort: "Sort numbers: 3, 1, 2." Thanks.'],
                          copies=True, answer='1, 2, 3')

    def test_literal_text_and_word_counts_keep_their_data(self):
        self.check_inputs(['Count question marks: Are you coming?', 'Please count question marks: Are you coming.',
                           'Count words: Hello.', 'Count words: Hello. Please help!',
                           'Count values > 5: 1, 5, 6, 8', 'Please count values < 5: 1, 5, 6, 8',
                           'Sort the words in this text: Hello.', 'Please sort the words in this text: Hello. Please help!',
                           'Count commas: first second', 'Please count commas: first, second',
                           'Return the exact text: Title', 'Please return the exact text: TITLE',
                           'Return the exact text: Hello. Thanks!', 'Please return the exact text: Hello. Cheers!'])

    def test_returning_a_task_is_different_from_answering_it(self):
        self.check_inputs(['Sort numbers: 3, 1, 2', 'Return the task: Sort numbers: 3, 1, 2',
                           'Please return this task: “Sort numbers: 3, 1, 2”'])

    def test_qualifier_before_the_action_changes_the_task(self):
        self.check_inputs(['В порядке возрастания отсортируй: 3, 1, 2', 'В порядке убывания отсортируй: 3, 1, 2',
                           'In descending order, sort numbers: 3, 1, 2', 'In ascending order, sort numbers: 3, 1, 2'])

    def test_quoted_request_can_itself_start_with_a_courtesy(self):
        self.check_inputs(['Please sort numbers: 3, 1, 2', 'Return the answer to “Please sort numbers: 3, 1, 2”',
                           'Hello, please sort numbers: 3, 1, 2!',
                           'Format the answer to this request: “Kindly sort numbers: 3, 1, 2”',
                           'Return the answer to this task: “Return the answer to ‘Please sort numbers: 3, 1, 2’”. Thank you!'],
                          copies=True, answer='1, 2, 3')

    def test_acknowledgement_outside_a_quotation_is_not_new_data(self):
        self.check_inputs(['Translate to French: “Hello!”', 'Please translate to French: “Hello!” Thanks!'],
                          copies=True, answer='Bonjour !')

    def test_comma_in_supplied_prose_does_not_make_it_a_list(self):
        self.check_inputs(['Sort the words in this text: Hello, friend.',
                           'Please sort the words in this text: Hello, friend. Please help!',
                           'Sort the words in this text: Hello, friend. Thanks!',
                           'Sort the words in this text: Hello, friend. Cheers!'])

    def test_answer_wrapper_preserves_a_qualifier_before_the_action(self):
        task = 'In descending order, sort numbers: 3, 1, 2'
        self.check_inputs([task, f'Return the answer to “{task}”', task + ' Thanks!'], copies=True, answer='3, 2, 1')

    def test_courtesy_after_a_numeric_list_does_not_need_a_period(self):
        endings = ('Thanks!', 'Much appreciated!', 'Cheers!', 'Please help!', 'All good!', 'Many thanks!', 'Take care!')
        self.check_inputs(['Sort numbers: 3, 1, 2 ' + s for s in endings], copies=True, answer='1, 2, 3')
        self.assertEqual(self.choice('abstain', 'insufficient_evidence')['complete_tasks'], 1)

    def test_polite_words_can_be_part_of_the_last_list_item(self):
        self.check_inputs(['Sort these two-word phrases: Good bye, Yes please',
                           'Please sort these two-word phrases: Good bye, Yes thanks',
                           'Sort these comma-separated phrases: yes, no',
                           'Sort these comma-separated phrases: yes, no thanks',
                           'Sort items: first, no', 'Sort items: first, no thanks'])

    def test_instruction_arguments_preserve_literal_case_and_spacing(self):
        self.check_inputs(['Count case-sensitive occurrences of A: A A a',
                           'Please count case-sensitive occurrences of a: A A a',
                           'Count occurrences of "A  B": A  B A B', 'Now count occurrences of "A B": A  B A B'])

    def test_literal_input_includes_whitespace_after_the_separator(self):
        self.check_inputs(['Count leading spaces after the colon: X', 'Please count leading spaces after the colon:  X',
                           'Count tabs after the colon:\tX', 'Now count tabs after the colon: X',
                           'Count newlines after the colon: X', 'Now count newlines after the colon:\nX',
                           'Count dots after the colon: "A".', 'Please count dots after the colon: "A"',
                           'Return the exact text after the colon: "A"',
                           'Please return the exact text after the colon: "A" Thanks!'])

    def test_literal_input_keeps_escape_spelling_and_leading_arguments(self):
        self.check_inputs([r'Count backslashes in this text: "\u0041"', 'Please count backslashes in this text: "A"',
                           'A is the target letter, count exact matches: A a a',
                           'Please a is the target letter, count exact matches: A a a'])

    def test_json_request_can_use_equivalent_string_spellings(self):
        self.check_inputs([r'Extract value as JSON: {"k":"\u0041"}', 'Please extract value as JSON: {"k":"A"}'],
                          copies=True, answer='"A"')

    def test_json_request_does_not_decode_a_literal_escape_twice(self):
        self.check_inputs([r'Extract value as JSON: {"k":"\\u0041"}',
                           r'Please extract value as JSON: {"k":"\u0041"}',
                           r'Extract value as JSON: {"a":"foo\", \"b \": \"bar"}',
                           'Now extract value as JSON: {"a":"foo", "b ": "bar"}'])

    def test_json_output_does_not_change_the_supplied_text(self):
        self.check_inputs([r'Count backslashes and return the count as JSON: "\u0041"',
                           'Please count backslashes and return the count as JSON: "A"'])

    def test_extracting_a_named_field_compares_values(self):
        self.check_inputs([r'Extract field k from JSON: {"k":"\u0041","K":"z"}',
                           'Please extract field k from JSON: {"k":"A","K":"z"}'], copies=True, answer='A')

    def test_equivalent_selector_cannot_supply_a_deciding_vote(self):
        requests = [f'Extract field code from JSON: {json.dumps({"code": v})}' for v in range(6)]
        before = self.check_inputs(requests)
        self.choice('abstain', 'insufficient_evidence')
        with patch.object(results, 'time') as clock:
            clock.time.return_value = time.time() + 8 * 90000
            self.send('alias', r'Extract field "c\u006fde" from JSON: {"code": 0}')
            after = self.scheduled()
        self.assertEqual(after['matched_tasks'], 6)
        self.assertEqual(after['comparisons'], before['comparisons'])
        self.choice('abstain', 'insufficient_evidence')
        self.assertEqual(len(self.calls), 24)

    def test_escaped_selector_with_a_colon_matches_only_its_own_name(self):
        self.check_inputs([r'Извлеки поле "часть\u003a 2" из JSON: {"часть: 2":"A"}',
                           'Пожалуйста, извлеки поле «часть: 2» из JSON: {"часть: 2":"A"}'],
                          copies=True, answer='A')

    def test_field_extraction_preserves_the_document_task_and_literal_spelling(self):
        document = '{"path":"A","Path":"B"}'
        self.check_inputs([r'Extract field "p\u0061th" from JSON: ' + document,
                           'Extract field Path from JSON: ' + document,
                           'Extract field path from JSON: {"path":"B","Path":"A"}',
                           'Extract the raw spelling of field path from JSON: ' + document,
                           r'Extract the raw spelling of field "p\u0061th" from JSON: ' + document])

    def test_stored_selector_alias_keeps_costs_without_an_independent_leader(self):
        from scripts import learning_followup_samples as samples

        # An older worker compared the original instruction and the parsed document.
        requests = [f'Extract JSON key city: {json.dumps({"city": v})}' for v in range(6)]
        requests.append(r'Extract JSON key "cit\u0079": {"city": 0}')
        with patch.object(samples, '_request_key', lambda text: samples._request_parts(text)[:2]):
            before = self.check_inputs(requests)
            self.choice('published', 'consistent_wins')
        group, = self.choice('abstain', 'dependent_inputs')['groups']
        self.assertIsNone(group['leader'])
        self.assertNotIn('error_bound', group)
        self.assertEqual(self.status()['comparisons'], before['comparisons'])
        self.assertEqual(self.scheduled()['matched_tasks'], 7)
        self.assertEqual(len(self.calls), 28)

    def test_a_different_field_can_supply_an_independent_input(self):
        self.check_inputs([r'Extract field k from JSON: {"k":"\u0041","K":"z"}',
                           'Please extract field K from JSON: {"k":"A","K":"z"}'])

    def test_explicit_raw_extraction_keeps_json_escape_sequences(self):
        self.check_inputs([r'Extract the raw spelling of field k from JSON: {"k":"\u0041"}',
                           'Please extract the raw spelling of field k from JSON: {"k":"A"}',
                           r'Extract backslashes from JSON: {"k":"\u0041"}',
                           'Please extract backslashes from JSON: {"k":"A"}'])

    def test_field_named_literal_is_still_a_json_value(self):
        self.check_inputs([r'Extract field "literal" from JSON: {"literal":"\u0041"}',
                           'Please extract field "literal" from JSON: {"literal":"A"}'], copies=True, answer='A')

    def test_json_source_offsets_and_escape_spellings_are_literal(self):
        instruction = 'Extract the zero-based byte offset of the opening quote of field k from JSON: '
        self.check_inputs([instruction + r'{"p":"\u0041","k":"z"}',
                           'Please ' + instruction + '{"p":"A","k":"z"}',
                           r'Extract field k from JSON preserving escapes: {"k":"\u0041"}',
                           'Please extract field k from JSON preserving escapes: {"k":"A"}'])

    def test_spacing_before_the_json_input_does_not_add_a_vote(self):
        self.check_inputs([r'Extract field k from JSON : {"k":"\u0041"}',
                           'Please extract field k from JSON: {"k":"A"}',
                           'Now extract  field k from JSON\t: {"k":"A"}'], copies=True, answer='A')

    def test_colon_in_a_quoted_json_key_is_part_of_the_selector(self):
        self.check_inputs([r'Extract field "urn:key" from JSON: {"urn:key":"\u0041"}',
                           'Please extract field "urn:key" from JSON: {"urn:key":"A"}'], copies=True, answer='A')

    def test_distinct_requirements_and_quoted_data_survive_copy_matching(self):
        self.check_inputs(['Sort these values: 42, 16, 8. Use descending order.',
                           'Please sort these values: 42, 16, 8. Use ascending order.',
                           'Translate the result to French: “Sort these color names: green, blue.”',
                           'Translate the result to Spanish: “Sort these color names: green, blue.”',
                           'Translate: Hello. Sort numbers: 3, 1, 2', 'Translate: Goodbye. Sort numbers: 3, 1, 2',
                           'Translate: Good morning. Thanks!', 'Translate: Good morning. Cheers!',
                           'Return the answer in French to: “Sort these color names: green, blue.”',
                           'Return the answer in Spanish to: “Sort these color names: green, blue.”'])

    def test_longer_numeric_input_is_a_distinct_task(self):
        self.check_inputs(['Sort these values: ' + data for data in ('42, 16, 8.', '42, 16, 8.5.', '42, 16, 8, 92.')])

    def test_late_answer_to_earlier_copy_cannot_repeat_a_consumed_trial(self):
        self.open_window()
        learning.observe(self.project, 'codex', 'earlier', 'first', 'user', 'Please ' + REQUEST, [],
                         defer_feedback=True)
        self.send('completed')
        self.assertEqual(self.scheduled()['matched_tasks'], 1)
        self.send('earlier', send_user=False)
        with patch.object(results, 'time') as clock:
            clock.time.return_value = time.time() + 90000
            report = self.scheduled()
        self.assertEqual(len(self.calls), 4)
        self.assertEqual((report['matched_tasks'], report['ready']), (1, 0))

    def test_distinct_inputs_can_have_identical_answers(self):
        self.check_inputs([f'Please count these values: {42 + i}, 16, 8.' for i in range(7)], answer='3 values')
        self.assertEqual(self.choice('published')['groups'][0]['weakest_wins'], 7)

    def test_confirmed_input_differences_survive_a_shared_word_key(self):
        pairs = [
            ('Sort these values:', '-42, 16, 8.', '42, 16, 8.'),
            ('Sort these values:', '8.5, 16, 42.', '8, 5, 16, 42.'),
            ('Count question marks in:', 'Are you coming?', 'Are you coming.'),
            ('Return the exact text:', 'Title', 'TITLE'),
            ('Count values:', '> 5', '< 5')]
        for task, left, right in pairs:
            self.assertEqual(learning.prompt_key(task + ' ' + left), learning.prompt_key(task + ' ' + right))
        self.check_inputs([f'{task} {value}' for task, left, right in pairs for value in (left, right)])
        self.assertEqual(self.choice('published', 'consistent_wins')['complete_tasks'], 10)
        self.assertEqual(self.entered(), [])
        self.assertEqual(len(self.entered(assessment=True)), 10)

    def test_shared_word_key_does_not_make_list_formatting_independent(self):
        self.check_inputs(['Sort these values: 42, 16, 8.', 'Sort these values: 42; 16; 8',
                           'Sort these values: 42 16 8', 'Sort these values: +42; 16; 8;'], copies=True)

    def test_returning_text_does_not_make_list_separators_literal(self):
        instruction = 'Sort numbers and return the result as plain text: '
        self.check_inputs([instruction + '42, 16, 8.', instruction + '+42; 16; 8.'], copies=True)

    def test_delimiters_around_a_translation_are_not_part_of_the_quoted_text(self):
        instruction = 'Translate the text inside the quotes to French: '
        self.check_inputs([instruction + '"Good morning"', instruction + '“Good morning”'], copies=True)

    def test_only_the_text_inside_the_quotes_is_counted(self):
        self.check_inputs(['Count characters inside the quotes: "Hello"',
                           'Count characters inside the quotes: “Hello”'], copies=True)

    def test_explicit_inclusion_keeps_the_quote_characters(self):
        instruction = 'Return the exact text including the quotes: '
        self.check_inputs([instruction + '"Hello"', instruction + '“Hello”'])

    def test_existing_json_field_names_can_differ_only_in_case(self):
        requests = [r'Extract field k from JSON: {"k":"\u0041","K":"z"}',
                    'Please extract field k from JSON: {"k":"A","K":"z"}',
                    'Please extract field K from JSON: {"k":"A","K":"z"}',
                    'Now extract field K from JSON: {"k":"A","K":"z"}']
        self.open_window()
        with patch.object(results, 'time') as clock:
            clock.time.return_value = time.time()
            for i, prompt in enumerate(requests):
                clock.time.return_value += 90000
                self.send(f'day{i}', prompt, answer='A' if i < 2 else 'z')
                self.assertEqual(self.scheduled()['matched_tasks'], 1 if i < 2 else 2)
        self.assertEqual(len(self.calls), 8)

    def test_numeric_operators_and_explicit_literal_selectors_are_data(self):
        self.check_inputs(['Calculate: 8 + 5', 'Calculate: 8 - 5', 'Calculate: -42', 'Calculate: 42',
                           'Calculate: 8 × 5', 'Calculate: 8 ÷ 5',
                           'Sort numbers: .5, 16, 8', 'Sort numbers: 5, 16, 8',
                           'Count case-sensitive occurrences of A in this text: A A a',
                           'Count case-sensitive occurrences of a in this text: A A a'])

    def test_stored_numeric_difference_needs_the_original_before_reporting(self):
        before = self.check_inputs(['Sort these values: -42, 16, 8.',
                                    *(f'Sort these values: {42 + i}, 16, 8.' for i in range(6))])
        self.choice('published', 'consistent_wins')
        with learning.connection(self.config) as db:
            db.execute("UPDATE observed_turns SET prompt='Sort these values: 42, 16, 8.' WHERE session='day0'")
        self.choice('abstain', 'dependent_inputs')
        with learning.connection(self.config) as db:
            db.execute("UPDATE observed_turns SET prompt='Sort these values: -42, 16, 8.',answer='Changed' "
                       "WHERE session='day0'")
        self.choice('abstain', 'dependent_inputs')
        self.assertEqual(self.status()['comparisons'], before['comparisons'])
        self.assertEqual(len(self.calls), 28)

    def test_stored_copy_keeps_pairs_and_costs_without_an_independent_leader(self):
        from scripts.learning_journal import _digest

        before = self.series(['+--'] * 7)
        self.choice('published')
        # Reconstruct a trial admitted by an earlier release, including its original text binding.
        with learning.connection(self.config) as db:
            attempt, user, answer = db.execute(
                'SELECT id,user_seq,answer_seq FROM outcome_attempts ORDER BY user_seq DESC LIMIT 1').fetchone()
            text, reply = 'Please sort these values: 500, 11, 165.', '11, 165, 500'
            key = learning.prompt_key(text)
            db.execute('UPDATE messages SET excerpt=?,case_key=? WHERE seq=?', (text, key, user))
            db.execute('UPDATE messages SET excerpt=? WHERE seq=?', (reply, answer))
            db.execute('UPDATE followup_samples SET prompt_key=?,prompt_words=7,answer_key=?,dialogue_hash=? '
                       'WHERE attempt=?', (key, learning.prompt_key(reply), _digest(text, reply), attempt))
        stored = self.choice('abstain', 'dependent_inputs')
        group, = stored['groups']
        self.assertIsNone(group['leader'])
        self.assertNotIn('error_bound', group)
        self.assertNotIn('weakest_wins', group)
        self.assertEqual(self.status()['comparisons'], before['comparisons'])
        self.assertEqual(len(self.calls), 28)

    def test_withdrawn_hermes_profile_cannot_supply_stored_inputs(self):
        from scripts import learning_profile
        from tests.test_learning_followup_samples import ProfileSampleTests

        self.rules['harnesses'] = {'hermes': {'model': 'synthetic:test'}}
        self.enable()
        profile = ProfileSampleTests.enroll(self)
        self.open_window()
        with patch.object(results, 'time') as clock:
            clock.time.return_value = time.time()
            for i in range(2):
                clock.time.return_value += 90000
                self.send(f'day{i}', f'Sort these values: {42 + i}, 8.', answer=f'8, {42 + i}',
                          client='hermes', profile=profile)
                ProfileSampleTests.sync(self, profile, f'day{i}')
                before = self.scheduled()
        self.choice('abstain', 'insufficient_evidence')
        ProfileSampleTests.enroll(self, automatic=False)
        with patch.object(learning_profile, 'profile_database', side_effect=AssertionError('withdrawn profile')):
            self.choice('abstain', 'dependent_inputs')
            self.assertEqual(self.status()['comparisons'], before['comparisons'])
        self.assertEqual(len(self.calls), 8)

    def test_changed_original_cannot_certify_stored_independence(self):
        self.series(['+--'] * 2)
        with learning.connection(self.config) as db:
            db.execute("UPDATE messages SET excerpt='Other task' WHERE role='user' AND session='day0'")
        self.choice('abstain', 'dependent_inputs')
        self.assertEqual(len(self.calls), 8)

    def test_missing_grade_or_interrupted_run_cannot_be_skipped(self):
        self.series(['+--'] * 8)
        with learning.connection(self.config) as db:
            db.execute("UPDATE followup_runs SET grades=NULL,state='interrupted' "
                       "WHERE updated=(SELECT max(updated) FROM followup_runs)")
        self.assertEqual(self.choice('abstain', 'incomplete_comparison')['complete_tasks'], 7)
        with learning.connection(self.config) as db:
            db.execute("""UPDATE followup_runs SET grades='{"published":"pass","without_skill":"fail"}',
                          state='matched' WHERE state='interrupted'""")
        self.choice('abstain', 'incomplete_comparison')

    def test_pass_ties_and_cheaper_answers_do_not_prove_equal_quality_or_net_savings(self):
        def prices(run, reply, folder):
            cost = .01 if self.calls[-1][0] == 'published' else .5
            write_json(folder / 'usage.json', {'executor': {'total_tokens': 10, 'cost': cost}})

        self.modify = prices
        report = self.series(['+++'])
        self.assertLess(report['comparisons'][0]['comparisons'][0]['resource_delta']['cost_usd']['total'], 0)
        self.choice('abstain', 'quality_parity_unproven')


class HermesResponseTests(ReplayFixture):
    def setUp(self):
        super().setUp()
        from tests.test_learning_followup_samples import ProfileSampleTests
        self.rules['harnesses'] = {'hermes': {'model': 'synthetic:test'}}
        self.enable()
        self.profile = ProfileSampleTests.enroll(self)
        self.open_window()
        self.clock = self.enterContext(patch.object(results, 'time'))
        self.clock.time.return_value = time.time()
        self.enterContext(patch.object(scoring, 'shuffled', side_effect=list))

    def trial(self, day, **receipts):
        from tests.test_learning_followup_samples import ProfileSampleTests

        def respond(run, reply, folder):
            arm = self.calls[-1][0]
            default = 'served-grader' if arm == 'judge' else 'served-solver'
            run.pop('response_models', None)
            key = 'solver' if arm != 'judge' and arm not in receipts else arm
            run.update(receipts.get(key, {'response_models': [default]}))

        self.modify = respond
        self.clock.time.return_value += 90000
        session = f'day{day}'
        self.send(session, f'Sort these values: {day + 42}, 8.', answer=f'8, {day + 42}',
                  client='hermes', profile=self.profile)
        ProfileSampleTests.sync(self, self.profile, session)
        return self.scheduled()

    def test_equal_solvers_can_use_a_distinct_judge(self):
        report = self.trial(0)
        self.assertEqual(report['matched_tasks'], 1)
        self.assertNotIn('served-', json.dumps(report))
        self.assertEqual(len(self.calls), 4)

    def test_changed_solver_stops_before_further_arms_and_preserves_usage(self):
        report = self.trial(0, published={'response_models': ['fallback']})
        self.assertEqual(report['dispatch'], 'environment_changed')
        self.assertEqual((report['calls_24h'], report['matched_tasks']), (2, 0))
        group, = report['comparisons']
        self.assertEqual(set(group['usage']), {'without_skill', 'published'})
        self.assertEqual(group['usage']['published']['cost_usd']['total'], .125)
        self.assertEqual(self.scheduled()['dispatch'], 'idle')
        self.assertEqual(len(self.calls), 2)

    def assert_split(self, role):
        self.trial(0)
        report = self.trial(1, **{role: {'response_models': ['fallback']}})
        self.assertEqual(report['matched_tasks'], 2)
        self.assertEqual([g['matched_tasks'] for g in report['comparisons']], [1, 1])
        decision, = self.status()['decisions']
        self.assertEqual((decision['choice'], decision['reason']), ('abstain', 'insufficient_evidence'))
        self.assertEqual(len(self.calls), 8)

    def test_solver_switch_does_not_pool_wins(self):
        self.assert_split('solver')

    def test_judge_switch_does_not_pool_wins(self):
        self.assert_split('judge')

    def test_missing_ambiguous_or_partial_solver_identity_cannot_supply_a_pair(self):
        cases = [{}, {'response_models': []}, {'response_models': [' ']}, {'response_models': 'served'},
                 {'response_models': ['a', 'b']}, {'response_models': ['a'], 'partial_response_models': True}]
        for i, receipt in enumerate(cases):
            report = self.trial(i, solver=receipt)
            self.assertEqual(report['dispatch'], 'unconfirmed_environment', receipt)
            self.assertEqual((report['calls_24h'], report['matched_tasks']), (1, 0))

    def test_missing_judge_identity_preserves_all_charges_but_no_grades(self):
        report = self.trial(0, judge={'response_models': []})
        self.assertEqual(report['dispatch'], 'unconfirmed_environment')
        self.assertEqual((report['calls_24h'], report['matched_tasks']), (4, 0))
        self.assertEqual(report['comparisons'][0]['graded_tasks'], 0)
        self.assertEqual(self.scheduled()['dispatch'], 'idle')
        self.assertEqual(len(self.calls), 4)

    def test_legacy_pairs_keep_their_grades_and_costs_without_a_recommendation(self):
        for day in range(7):
            report = self.trial(day)
        self.assertEqual(self.status()['decisions'][0]['choice'], 'published')
        with learning.connection(self.config) as db:
            db.execute("UPDATE followup_runs SET protocol=?", ('e' * 64,))
        saved = self.status()
        self.assertEqual(saved['matched_tasks'], 7)
        self.assertEqual(saved['comparisons'], [dict(report['comparisons'][0], protocol='e' * 64)])
        decision, = saved['decisions']
        self.assertEqual((decision['choice'], decision['reason']), ('abstain', 'unconfirmed_response_models'))
        self.assertIsNone(decision['groups'][0]['leader'])
        self.assertNotIn('error_bound', decision['groups'][0])
        self.assertEqual(self.scheduled()['dispatch'], 'idle')
        self.assertEqual(len(self.calls), 28)


class ReplayTests(ReplayFixture):
    def test_ordinary_input_before_publication_cannot_spend_followup_budget(self):
        self.rules.update(ab_before_apply=False, followup_comparisons=False)
        self.enable()
        self.inventory = learning.source_inventory(self.config)
        self.send('earlier', 'Kindly Sort these values: 42, 16, 8.', answer='incorrect')
        self.assertEqual(self.entered(), [('earlier', 'first')])
        self.rules.update(ab_before_apply=True, followup_comparisons=True)
        self.enable()
        self.open_window()
        self.send('copy', 'Please sort these values: 42, 16, 8.', client='codex_desktop')
        self.assertEqual(self.status()['reserved'], 1)
        first = self.scheduled()
        self.assertEqual((first['matched_tasks'], first['calls_24h'], len(self.calls)), (0, 0, 0))
        self.send('different', 'Please sort these values: -42, 16, 8.')
        second = self.scheduled()
        self.assertEqual((second['matched_tasks'], len(self.calls)), (1, 4))
        self.assertTrue(all(call[3]['request'].endswith('-42, 16, 8.') for call in self.calls))

    def test_excluded_ordinary_turn_still_counts_after_renewal(self):
        self.open_window()
        self.send('ordinary', 'Please ' + REQUEST, client='opencode', start=None)
        self.assertEqual(self.status()['exclusions'], {'not_a_new_session': 1})
        self.rules.update(ab_before_apply=False, followup_comparisons=False)
        self.enable()
        self.assertEqual(self.entered(), [('ordinary', 'first')])
        self.rules.update(ab_before_apply=True, followup_comparisons=True)
        self.enable()
        self.assess()
        window, = self.opened()
        while time.time_ns() // 1_000_000 <= window['opened_ms']:
            time.sleep(.001)
        self.send('copy', 'Kindly ' + REQUEST, answer='different response')
        self.assertEqual(self.status()['reserved'], 1)
        self.assertEqual(self.scheduled()['matched_tasks'], 0)
        self.assertEqual(self.calls, [])

    def test_recovered_copy_available_to_reflect_before_reservation_blocks_trial(self):
        from scripts import learning_desktop

        self.open_window()
        learning.observe(self.project, 'codex', 'candidate', 'first', 'user', REQUEST, [],
                         defer_feedback=True)
        with learning.connection(self.config) as db:
            self.assertTrue(learning_desktop._insert_pair(
                db, self.config, 'past', 'turn', 'Kindly ' + REQUEST, ANSWER, allow_partial=True))
        self.assertEqual(self.entered(), [('past', 'turn')])
        self.send('candidate', send_user=False)
        self.assertEqual(self.scheduled()['matched_tasks'], 0)
        self.assertEqual(self.calls, [])

    def test_pending_question_completed_after_reservation_stays_out_of_reflect(self):
        self.open_window()
        learning.observe(self.project, 'codex', 'earlier', 'first', 'user', 'Kindly ' + REQUEST, [],
                         defer_feedback=True)
        self.send('candidate')
        self.assertEqual(self.assess()['ready'], 1)
        self.send('earlier', send_user=False, start=None)
        self.assertEqual(self.entered(), [])
        self.assertEqual(self.scheduled()['matched_tasks'], 1)
        self.assertEqual(len(self.calls), 4)

    def test_scheduled_worker_measures_a_revision_once_without_training_on_the_task(self):
        self.rules['harnesses']['codex']['judge_model'] = 'other-model#low'
        self.enable()
        self.prepare()
        self.assertEqual(self.status()['reserved'], 1)
        self.assertEqual(self.calls, [])
        with (patch('scripts.learning_batch._plan', return_value=[]),
              learning.private_worker_file(self.state / 'worker.lock') as lock):
            report = learning_worker.work(self.config, lock_fd=os.dup(lock.fileno()))
        self.assertEqual(report['trigger']['kind'], 'scheduled')
        summary = report['followup_comparisons']
        self.assertEqual(summary['dispatch'], 'matched')
        self.assertEqual(summary['calls_24h'], 4)
        self.assertEqual(summary['matched_tasks'], 1)
        group, = summary['comparisons']
        self.assertEqual((group['version'], group['previous_version']),
                         (self.window['version'], self.window['previous_version']))
        self.assertEqual(len(group['comparisons']), 2)
        for pair in group['comparisons']:
            self.assertEqual((pair['wins'], pair['losses'], pair['pass_rate_delta']), (1, 0, 1))
            self.assertLess(pair['published_pass']['interval'][0], .5)
        self.assertEqual({k: r['tokens']['total'] for k, r in group['usage'].items()},
                         {arm: 10 for arm in [*self.answers, 'judge']})
        self.assertEqual(group['usage']['judge']['cost_usd']['total'], .125)
        self.assertEqual([x[2] for x in self.calls], ['test-model'] * 3 + ['other-model#low'])
        self.assertEqual(len({entry[4] for entry in self.calls}), 1)
        self.assertEqual({r['request'] for _, _, _, r, _ in self.calls}, {REQUEST})
        self.assertEqual(len({folder for _, folder, *_ in self.calls}), 4)
        self.assertTrue(all(not folder.parent.exists() for _, folder, *_ in self.calls))
        self.assertEqual(self.entered(), [])
        self.assertTrue(self.entered(assessment=True))
        self.assertEqual(self.scheduled()['ready'], 0)
        with learning.connection(self.config) as db:
            db.execute('PRAGMA query_only=ON')
            current = learning_assessment.current_assessment(db, self.config)
            self.assertEqual(current['controlled_comparison'], 'measured')
            self.assertEqual(current['followup_comparisons']['matched_tasks'], 1)
            saved = json.dumps(list(db.execute('SELECT * FROM followup_runs').fetchone()))
            for text in (REQUEST, ANSWER, 'in order', 'wrong order', 'ledger', str(self.project)):
                self.assertNotIn(text, saved)
        self.assertEqual(len(self.calls), 4)

    def test_new_skill_has_only_one_control_and_no_phantom_predecessor(self):
        self.prepare(new=True)
        self.grades['wrong order'] = 'pass'
        report = self.scheduled()
        self.assertEqual(report['calls_24h'], 3)
        pair, = report['comparisons'][0]['comparisons']
        self.assertEqual((pair['baseline'], pair['losses'], pair['pass_rate_delta']), ('without_skill', 1, -1))
        self.assertEqual(len(self.calls), 3)

    def test_identical_answers_are_a_tie_even_when_both_fail(self):
        self.prepare()
        self.answers = dict.fromkeys(self.answers, 'wrong order')
        summary = self.scheduled()
        for pair in summary['comparisons'][0]['comparisons']:
            self.assertEqual((pair['ties'], pair['pass_rate_delta'], pair['published_pass']['rate']), (1, 0, 0))

    def test_disagreeing_grades_on_the_same_answer_abstain(self):
        self.prepare()
        self.answers = dict.fromkeys(self.answers, 'in order')

        def inconsistent(run, reply, folder):
            if 'A' in reply:
                reply['A'] = 'fail'

        self.modify = inconsistent
        summary = self.scheduled()
        self.assertEqual(summary['states'], {'abstained': 1})
        self.assertEqual(summary['controlled_comparison'], 'not_measured')
        for pair in summary['comparisons'][0]['comparisons']:
            self.assertEqual((pair['unknown'], pair['ties'], pair['pass_rate_delta']), (1, 0, None))

    def test_partial_uncertainty_preserves_only_the_known_pair(self):
        self.prepare()
        self.grades['missing label'] = 'unknown'
        group, = self.scheduled()['comparisons']
        self.assertEqual(group['matched_tasks'], 1)
        self.assertEqual([c['matched_tasks'] for c in group['comparisons']], [1, 0])
        self.assertIsNone(group['comparisons'][1]['published_pass']['rate'])

    def test_all_permutations_preserve_the_label_mapping(self):
        from itertools import permutations
        for order in permutations(self.answers):
            with patch.object(scoring, 'shuffled', return_value=order):
                key, (prompt, schema) = scoring.blind(REQUEST, self.answers, 'codex')
            options = json.loads(prompt.splitlines()[-1])['answers']
            self.assertEqual(list(options), ['A', 'B', 'C'])
            reply = {label: self.grades[text] for label, text in options.items()}
            self.assertEqual(scoring.verdicts(reply, key, self.answers),
                             {'published': 'pass', 'previous_skill': 'fail', 'without_skill': 'fail'})

    def test_unknown_cost_is_not_zero(self):
        self.prepare()

        def no_usage(run, reply, folder):
            (folder / 'usage.json').unlink()

        self.modify = no_usage
        group, = self.scheduled()['comparisons']
        for values in group['usage'].values():
            self.assertEqual(values['tokens']['unknown_count'], 1)
            self.assertIsNone(values['cost_usd']['total'])
        for pair in group['comparisons']:
            self.assertEqual(pair['resource_delta']['tokens']['unknown_count'], 1)
            self.assertIsNone(pair['resource_delta']['cost_usd']['total'])

    def test_only_known_pairs_share_cost_and_quality_denominators(self):
        self.prepare()
        self.grades['missing label'] = 'unknown'

        def prices(run, reply, folder):
            units = {'without_skill': 13, 'previous_skill': 5, 'published': 7, 'judge': 29}
            weight = units[self.calls[-1][0]]
            write_json(folder / 'usage.json', {'executor': {'total_tokens': weight, 'cost': weight / 64}})

        self.modify = prices
        group, = self.scheduled()['comparisons']
        known, unsure = group['comparisons']
        self.assertEqual(known['resource_delta']['tokens']['total'], -6)
        self.assertEqual(known['resource_delta']['cost_usd']['total'], -6 / 64)
        self.assertEqual(known['resource_delta']['elapsed_ms']['known_count'], 1)
        self.assertEqual(unsure['resource_delta']['tokens']['known_count'], 0)
        self.assertIsNone(unsure['resource_delta']['tokens']['total'])
        self.assertEqual(group['usage']['judge']['tokens']['total'], 29)

    def test_solver_and_judge_versions_partition_aggregates(self):
        with patch.object(results, 'time') as clock:
            clock.time.return_value = 10
            self.prepare()
            self.assertEqual(self.scheduled()['matched_tasks'], 1)

            def version(run, reply, folder):
                if 'A' in reply or len(self.calls) > 8:
                    run['environment']['server_version'] = 'two'

            self.modify = version
            for name, request in [('two', 'Sort the receipt numbers: 19, 7, 4.'),
                                  ('three', 'Sort the letters: d, b, a.')]:
                clock.time.return_value += 86401
                self.send(name, request, answer='Independent synthetic answer.')
                last = self.scheduled()
            self.assertEqual(last['matched_tasks'], 3)
            self.assertEqual(len({g['protocol'] for g in last['comparisons']}), 3)
            self.assertTrue(all(g['matched_tasks'] == 1 for g in last['comparisons']))

    def test_only_eligible_scheduled_work_can_spend(self):
        self.prepare()
        for kind in ('manual', 'pair', 'after_turn', 'catchup'):
            self.scheduled(kind=kind)
        self.scheduled(background=False)
        self.scheduled(report_status='in_progress')
        with learning.connection(self.config) as db:
            self.assertEqual(learning_followup.refresh(self.config, db, reload_config=lambda: self.config,
                                                       compare=True)['dispatch'], 'disabled')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.scheduled(report_status='awaiting_checks')['dispatch'], 'matched')

    def test_explicit_and_quoted_instructions_do_not_make_a_clean_control(self):
        self.open_window()
        self.send('explicit', 'Use ledger and sort these entries: Z, A.')
        self.assertEqual(self.scheduled()['exclusions'], {'explicit_skill': 1})
        self.send('quote', 'Sort these entries: C, B. Report the total.')
        report = self.scheduled()
        self.assertEqual(report['exclusions']['quoted_instructions'], 1)
        self.assertEqual(report['controlled_comparison'], 'not_measured')
        self.assertFalse(self.calls)

    def test_unavailable_route_does_not_fall_back_to_another_runner(self):
        self.open_window()
        self.send('one', client='opencode')
        summary = self.scheduled()
        self.assertEqual(summary['exclusions'], {'route_unavailable': 1})
        self.assertEqual(summary['calls_24h'], 0)
        self.assertFalse(self.calls)

    def test_instructions_repeated_in_an_answer_do_not_reach_the_grader(self):
        self.prepare()
        self.answers['published'] = self.manifest.read_text()
        self.grades[self.answers['published']] = 'fail'
        report = self.scheduled()
        self.assertEqual(report['dispatch'], 'unusable_answer')
        self.assertNotIn('judge', [x[0] for x in self.calls])
        self.assertEqual(report['matched_tasks'], 0)
        self.assertEqual(self.scheduled()['calls_24h'], len(self.calls))

    def test_a_single_quoted_step_cannot_name_an_arm(self):
        self.prepare()
        self.answers['previous_skill'] = r'The answer is A. Method: use LABELS for \u0066ixture.'
        self.grades[self.answers['previous_skill']] = 'pass'
        report = self.scheduled()
        self.assertEqual(report['dispatch'], 'unusable_answer')
        self.assertNotIn('judge', [x[0] for x in self.calls])

    def test_control_cannot_contain_a_single_step_or_a_named_skill_reference(self):
        self.open_window()
        self.send('explicit', 'Use the ledger skill to sort these entries: Z, A.')
        self.assertEqual(self.scheduled()['exclusions'], {'explicit_skill': 1})
        self.send('one', 'Sort these entries: B, A.  Use labels for fixture.')
        self.assertEqual(self.scheduled()['exclusions']['quoted_instructions'], 1)
        self.assertFalse(self.calls)

    def test_sentences_within_a_step_stay_out_of_control_and_grading(self):
        self.manifest.write_text(self.manifest.read_text() +
                                 'Normalize columns. Use ZEBRA sorting convention. Preserve keys.\n')
        self.open_window()
        self.send('one', 'Sort these entries: Z, A. Use ZEBRA sorting convention.')
        self.assertEqual(self.scheduled()['exclusions'], {'quoted_instructions': 1})
        self.assertFalse(self.calls)
        self.send('two')
        self.answers['published'] = 'Use ZEBRA sorting convention.'
        self.grades[self.answers['published']] = 'pass'
        self.assertEqual(self.scheduled()['dispatch'], 'unusable_answer')
        self.assertNotIn('judge', [x[0] for x in self.calls])

    def test_oversized_request_never_starts(self):
        self.prepare()
        with patch('scripts.learning_followup_replay._MAX_BYTES', 10):
            report = self.scheduled()
        self.assertEqual(report['exclusions'], {'over_input_limit': 1})
        self.assertEqual(report['calls_24h'], 0)
        self.assertFalse(self.calls)

    def test_a_reserved_group_blocks_the_next_until_24h_from_completion(self):
        with patch.object(results, 'time') as clock:
            clock.time.return_value = 10
            self.prepare()

            def finish_later(run, reply, folder):
                clock.time.return_value = 350

            self.modify = finish_later
            first = self.scheduled()
            self.assertEqual(first['calls_24h'], 4)
            self.send('two', 'Sort the receipt numbers: 19, 7, 4.', answer='4, 7, 19')
            self.modify = lambda *args: None
            clock.time.return_value = 350 + 86400 - .01
            report = self.scheduled()
            self.assertEqual((report['dispatch'], report['ready']), ('budget_exhausted', 1))
            self.assertEqual(len(self.calls), 4)
            clock.time.return_value += .02
            second = self.scheduled()
            self.assertEqual((second['dispatch'], second['ready']), ('matched', 0))
            self.assertEqual((second['matched_tasks'], second['calls_24h']), (2, 4))
            self.assertEqual(len(self.calls), 8)

    def test_charge_outlives_the_retained_decision(self):
        self.prepare()
        first = self.scheduled()
        with learning.connection(self.config) as db:
            db.execute('DELETE FROM outcome_attempts')
            self.assertEqual(tuple(db.execute('SELECT attempt,usage,grades FROM followup_runs').fetchone()),
                             (None, None, None))
        seen = self.status()
        self.assertEqual(seen['calls_24h'], 4)
        self.assertEqual(seen['input_bytes_24h'], first['input_bytes_24h'])
        self.assertEqual(seen['comparisons'], [])

    def test_crash_after_admission_cannot_repeat_an_uncertain_charge(self):
        self.prepare()

        def crash(*args):
            raise KeyboardInterrupt

        self.modify = crash
        with self.assertRaises(KeyboardInterrupt):
            self.scheduled()
        report = self.scheduled()
        self.assertEqual(report['states'], {'interrupted': 1})
        self.assertEqual((report['calls_24h'], report['matched_tasks'], len(self.calls)), (4, 0, 1))
        self.assertEqual(self.entered(), [])

    def test_local_deferral_before_any_admission_can_resume(self):
        self.prepare()
        with patch.object(runtime, 'run_model', side_effect=learning_dispatch.Deferred('service_unavailable')):
            report = self.scheduled()
        self.assertEqual((report['calls_24h'], report['ready']), (0, 1))
        self.assertEqual(self.scheduled()['matched_tasks'], 1)
        self.assertEqual(len(self.calls), 4)

    def test_unadmitted_preflight_is_not_billed(self):
        self.prepare()

        def preflight(prompt, folder, model, **options):
            uid = 'c' * 32
            learning_dispatch.start_preparation(folder, uid)
            return {'run_id': uid, 'status': 'runner_error'}

        with patch.object(runtime, 'run_model', side_effect=preflight):
            report = self.scheduled()
        self.assertEqual((report['states'], report['calls_24h']), ({'unavailable': 1}, 0))

    def test_solver_timeout_does_not_run_another_arm_or_retry(self):
        self.prepare()

        def timeout(run, reply, folder):
            if len(self.calls) == 2:
                run['status'] = 'timeout'

        self.modify = timeout
        self.assertEqual(self.scheduled()['dispatch'], 'timeout')
        settled = self.scheduled()
        self.assertEqual((settled['calls_24h'], len(self.calls), settled['matched_tasks']), (2, 2, 0))
        self.assertEqual(settled['states'], {'timeout': 1})

    def test_admission_loss_with_pending_attempt_is_not_refunded(self):
        self.prepare()
        lost = runtime.ModelLaunchDenied()
        lost.previous_attempts = 1
        with patch.object(runtime, 'run_model', side_effect=lost):
            first = self.scheduled()
        self.assertEqual((first['calls_24h'], first['dispatch']), (1, 'discarded'))
        self.assertEqual(self.scheduled()['calls_24h'], 1)
        self.assertFalse(self.calls)

    def test_changed_snapshot_interrupts_before_second_arm(self):
        self.prepare()
        self.modify = lambda *args: self.manifest.write_text('The owner edited this skill.')
        result = self.scheduled()
        self.assertEqual(result['states'], {'discarded': 1})
        self.assertEqual((len(self.calls), result['matched_tasks']), (1, 0))

    def test_withdrawal_after_judge_discards_the_verdict(self):
        self.prepare()

        def withdraw(run, reply, folder):
            if 'A' in reply:
                self.rules['ab_before_apply'] = False
                self.enable()

        self.modify = withdraw
        self.scheduled()
        self.assertEqual(len(self.calls), 4)
        with learning.connection(self.config) as db:
            self.assertEqual(tuple(db.execute("SELECT state,calls,grades FROM followup_runs").fetchone()),
                             ('discarded', 4, None))
        self.assertFalse(self.status()['enabled'])

    def test_replaced_user_evidence_invalidates_pending_grades(self):
        self.prepare()

        def replace(run, reply, folder):
            with learning.connection(self.config) as db:
                db.execute("UPDATE messages SET excerpt='Sort the letters: d, a.' WHERE role='user'")

        self.modify = replace
        self.assertEqual(self.scheduled()['states'], {'discarded': 1})
        self.assertEqual(len(self.calls), 1)

    def test_change_during_final_write_still_counts_spend_but_discards_grades(self):
        self.prepare()
        changes = []

        def watch(statement):
            if 'UPDATE followup_runs SET updated=' in statement and not changes:
                self.manifest.write_text('The owner edited this skill.')
                changes.append(True)

        def during_judge(run, reply, folder):
            if 'A' in reply:
                learning_dispatch.current().db.set_trace_callback(watch)

        self.modify = during_judge
        self.scheduled()
        self.assertEqual(changes, [True])
        self.assertEqual(len(self.calls), 4)
        with learning.connection(self.config) as db:
            row, = db.execute('SELECT state,calls,grades FROM followup_runs')
            self.assertEqual(tuple(row), ('discarded', 4, None))

    def test_reading_cases_does_not_hold_a_journal_writer(self):
        from scripts import learning_followup_samples as samples
        self.prepare()
        windows = []
        original = samples._protected_examples

        def inspect(config, db):
            windows.append(db.in_transaction)
            return original(config, db)

        with patch.object(samples, '_protected_examples', side_effect=inspect):
            self.assertEqual(self.scheduled()['matched_tasks'], 1)
        self.assertTrue(windows)
        self.assertNotIn(True, windows)

    def test_reused_session_is_not_independent(self):
        self.prepare()

        def duplicate(run, reply, folder):
            run['thread_id'] = 'first'

        self.modify = duplicate
        self.assertEqual(self.scheduled()['dispatch'], 'unconfirmed_environment')
        self.assertEqual(len(self.calls), 2)

    def test_changed_solver_environment_cannot_form_a_pair(self):
        self.prepare()

        def change(run, reply, folder):
            run['environment']['server_version'] = str(len(self.calls))

        self.modify = change
        self.assertEqual(self.scheduled()['dispatch'], 'environment_changed')
        self.assertEqual(len(self.calls), 2)

    def test_malformed_grade_never_converts_to_a_loss(self):
        self.prepare()

        def incomplete(run, reply, folder):
            reply.pop('C', None)

        self.modify = incomplete
        report = self.scheduled()
        self.assertEqual((report['states'], report['matched_tasks']), ({'invalid': 1}, 0))
        self.assertEqual(report['comparisons'][0]['graded_tasks'], 0)
        self.assertIsNone(report['comparisons'][0]['comparisons'][0]['pass_rate_delta'])

    def test_empty_solver_reply_stops_before_grading(self):
        self.prepare()
        self.answers = dict.fromkeys(self.answers, '')
        self.assertEqual(self.scheduled()['dispatch'], 'unusable_answer')
        self.assertEqual(len(self.calls), 1)
