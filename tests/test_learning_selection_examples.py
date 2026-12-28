"""Selection drafts must not change quality cases or invent another independent task."""
from copy import deepcopy
import json
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.learning import prompt_key
from scripts.learning_observations import declared_check, derived_cases
from scripts.learning_selection_examples import hypothesis, session_pair
from scripts.learning_triggers import qualify


def observation(index, name, *, kind='success'):
    prompt = f'Create an action list in meetings-{name}.csv from the meeting notes: {name} has a task.'
    check = declared_check('[skillcraft-check:{"file":"meetings-' + name + '.csv","contains":"PrivateColumn"}]')
    return {'id': index, 'kind': kind, 'independent': 'prompt:' + prompt_key(prompt),
            'details': json.dumps({'prompt': prompt, 'answer': 'private response', 'check': check})}


class SelectionExamplesTests(unittest.TestCase):
    def setUp(self):
        self.config = {'automation': {'ab_before_apply': True}}
        self.train, self.held = derived_cases([observation(1, 'Callisto'), observation(2, 'Cordelia')])

    def test_only_the_selection_projection_changes(self):
        saved = deepcopy((self.train, self.held))
        pair = session_pair(self.config, self.train, self.held)
        self.assertEqual(pair, session_pair(self.config, self.train, self.held))
        self.assertEqual(self.held[0]['group'], pair['group'])
        direct = pair['prompt']
        negative, = pair['trigger_negatives']
        self.assertNotEqual(direct, negative)
        for text in (direct, negative):
            self.assertIn('CSV', text)
            self.assertIn('meeting notes', text)
        self.assertIn('action list', direct)
        self.assertIn('already complete', negative)
        for private in ('Callisto', 'Cordelia', 'PrivateColumn', 'meetings-', 'private response'):
            self.assertNotIn(private, json.dumps(pair))
        self.assertEqual(saved, (self.train, self.held))
        self.assertEqual('PrivateColumn', self.held[0]['checks'][0]['value'])

    def test_a_replay_cannot_supply_a_missing_holdout(self):
        one = observation(1, 'Ariel')
        cases = derived_cases([one, dict(one, id=2)])
        self.assertEqual((1, 0), tuple(map(len, cases)))
        self.assertIsNone(session_pair(self.config, *cases))

    def test_reject_cross_split_aliases_and_synthetic_overlap(self):
        direct = session_pair(self.config, self.train, self.held)
        for change in ({'group': self.held[0]['group']}, {'id': self.held[0]['id']},
                       {'prompt': self.held[0]['prompt'].upper().replace(' ', ' / ')},
                       {'prompt': direct['prompt']}, {'prompt': direct['trigger_negatives'][0]}):
            with self.subTest(change=change):
                self.assertIsNone(session_pair(self.config, [{**self.train[0], **change}], self.held))

    def test_copied_fixture_bytes_are_not_independent(self):
        train = [dict(self.train[0], session_fixture_hashes={'input.txt': 'a' * 64})]
        held = [dict(self.held[0], session_fixture_hashes={'renamed.txt': 'a' * 64})]
        self.assertIsNone(session_pair(self.config, train, held))

    def test_none_when_not_permitted_or_when_owner_has_supplied_the_pair(self):
        denied = [{'automation': {'ab_before_apply': False}}, {}, {'automation_needs_approval': True},
                  {'automation': {'ab_before_apply': True, 'permissions': {'comparison': False}}}]
        denied.extend({'learning_permissions': {key: False}} for key in ('capture', 'background', 'comparison'))
        for config in [*denied, {'automation': {}}]:
            with self.subTest(config=config):
                self.assertIsNone(session_pair({**self.config, **config} if config else {}, self.train, self.held))
        for change in ({'trigger_negatives': ['Read the report.']}, {'protect': False},
                       {'id': 'approved'}, {'group': ''}):
            self.assertIsNone(session_pair(self.config, self.train, [{**self.held[0], **change}]))

    def test_original_and_fictional_probes_count_as_one_group_in_the_runner(self):
        pair = session_pair(self.config, self.train, self.held)
        with (tempfile.TemporaryDirectory() as tmp,
              patch('scripts.runtime.require_model_consent'),
              patch('scripts.run_eval.require_standard'),
              patch('scripts.run_eval.run_model') as model):
            root = Path(tmp)
            skill = root / 'meeting-tasks'
            skill.mkdir()
            (skill / 'SKILL.md').write_text('---\nname: meeting-tasks\ndescription: Report meeting actions.\n---\n')

            def execute(prompt, target, _model, **kwargs):
                return {'status': 'completed', 'harness': 'codex', 'triggered': prompt != pair['trigger_negatives'][0],
                        'environment': {'controlled': True, 'background': False, 'plugins': [],
                                        'configuration_fingerprint': 'fixture'}}

            model.side_effect = execute
            result = qualify(skill, self.held, root, {'codex': {'model': 'stand-in'}}, repeats=3,
                             timeout=10, runner=lambda *_: nullcontext(), selection_pair=pair)
            self.assertEqual('passed', result['trigger_validation'])
            self.assertEqual(3, model.call_count)
            report = Path(result['trigger_reports']['codex']).with_name('trigger-results.json')
            stats = json.loads(report.read_text())['summary']
            self.assertEqual((3, 1, 2, 1), tuple(stats[key] for key in ('unique_cases', 'unique_groups', 'tp', 'tn')))
            qualify(skill, self.held, root, {'codex': {'model': 'stand-in'}}, repeats=3,
                    timeout=10, runner=lambda *_: nullcontext(), selection_pair=pair)
            self.assertEqual(3, model.call_count)

    def test_nearby_task_keeps_language_and_changes_operation(self):
        case = dict(self.held[0], prompt='Удали дубли из таблицы и запиши результат в CSV.')
        pair = session_pair(self.config, self.train, [case])
        self.assertIn('уникальные', pair['prompt'])
        self.assertIn('вместе с повторами', pair['trigger_negatives'][0])
        self.assertEqual(pair['prompt'].split('. ', 1)[1], pair['trigger_negatives'][0].split('. ')[-1])

    def test_require_an_unambiguous_date_sort_before_adding_a_positive(self):
        source = self.held[0]
        for request in ('Sort rows by owner and keep the date column.',
                        'Order records by owner, keeping the date column.',
                        'Export the records and order them by owner, keeping the date column.',
                        'Отсортируй строки по имени, сохрани поле даты.',
                        'Sort dates by owner.', 'Упорядочь даты по имени.',
                        'Sort rows by date and owner.', 'Сортируй по дате, затем по имени.',
                        'Sort the rows with dates.', 'Отсортируй строки по датчику.',
                        'Sort rows by updated date.', 'Упорядочь записи по дате создания.',
                        'Sort rows by date and keep ties in alphabetical order.',
                        'Sort rows by date and keep the original order.',
                        'Sort rows by date and keep names sorted.',
                        'Sort rows by date and keep names alphabetical.',
                        'Sort rows by date and keep batches separate.',
                        'Sort rows by date and preserve grouping.',
                        'Сортируй по дате, сохраняя группировку.',
                        'Sort by date, keeping partitions.',
                        'Упорядочь строки по дате, сохраняя разделы.',
                        'Sort rows by date and preserve nesting.',
                        'Сортируй по дате, сохраняя вложенность.',
                        'Sort by date and keep specialHandling.',
                        'Сортируй по дате и сохрани структуру.',
                        'Sort rows by date and keep names A-Z.',
                        'Сортируй по дате, сохраняя границы групп.',
                        'Сортируй строки по дате и сохрани имена отсортированными.',
                        'Сортируй по дате, сохраняя группы отдельно.',
                        'Отсортируй по дате, сохрани исходный порядок.',
                        'Sort requests by name then by date.',
                        'Упорядочь список по дате и сохрани порядок.',
                        'Sort by date: then by owner.', 'Сортируй по дате:\nзатем по сумме.',
                        'Sort dates:\n2026-03-11, 2025-02-01\nReverse.',
                        'Sort dates: 2026-03-11, 2025-02-01\nA-Z.',
                        'Сортируй даты: 2026-03-11, 2025-02-01\nНаоборот.',
                        'Sort rows by date: names alphabetically within ties.',
                        'Упорядочь счета по дате: при равенстве имена в алфавитном порядке.',
                        'Sort invoices within groups by date.',
                        'Отсортируй строки внутри групп по дате.'):
            with self.subTest(request=request):
                held = dict(source, prompt=request)
                self.assertIsNone(session_pair(self.config, self.train, [held]))
                self.assertEqual(held['prompt'], request)
                self.assertTrue(held['protect'])

    def test_explicit_date_key_and_sorting_dates_keep_the_session_pair(self):
        for request, key in [('Sort the records by date and save meetings-Cordelia.csv.', 'by date'),
                             ('Order by date.', 'by date'),
                             ('Order records by date.', 'by date'),
                             ('Export receipts and sort them by date.', 'by date'),
                             ('Sort by date, keeping currency.', 'by date'),
                             ('Sort by date, keeping the specialHandling field.', 'by date'),
                             ('Сортируй по дате, сохраняя столбец категории.', 'по дате'),
                             ('Упорядочь счета по дате и верни таблицу.', 'по дате'),
                             ('Order by date. Save the table to meetings-Cordelia.csv.', 'by date'),
                             ('Сортируй по дате и сохрани список в meetings-Cordelia.csv.', 'по дате'),
                             ('Export the records and order them by date.', 'by date'),
                             ('Sort by date: 2026-03-11,Zoe, 2025-02-01,Ada.', 'by date'),
                             ('Sort dates: 2026-03-02, 2025-02-01.', 'by date'),
                             ('Sort invoices by date, keeping totals: Alpha 11/09, Beta 06/02.', 'by date'),
                             ('Упорядочь счета по дате, сохранив сумму.', 'по дате'),
                             ('Отсортируй строки по дате, сохрани поле имени.', 'по дате'),
                             ('Упорядочь даты.', 'по дате'),
                             ('Sort invoices by date. Return CSV.', 'by date'),
                             ('Отсортируй обращения по дате в meetings-Cordelia.csv.', 'по дате'),
                             ('Export the tasks and sort them by date.', 'by date'),
                             ('Сохрани результат, отсортируй его по дате.', 'по дате'),
                             ('Sort invoices by date, keeping the total column.', 'by date'),
                             ('Sort invoices by date, retaining the account number.', 'by date'),
                             ('Упорядочь счета по дате, сохраняя номер договора.', 'по дате'),
                             ('Упорядочь платежи по дате, сохранив столбец суммы.', 'по дате')]:
            with self.subTest(request=request):
                held = dict(self.held[0], prompt=request)
                pair = session_pair(self.config, self.train, [held])
                self.assertIsNotNone(pair)
                self.assertIn(key, pair['prompt'])
                self.assertEqual(pair['group'], held['group'])

    def test_check_for_overrides_after_a_colon_or_newline_but_allow_data(self):
        source = self.held[0]
        for request in ('Sort entries by date: keep the original order instead.',
                        'Preserve duplicates:\nRemove duplicates when there are more than two.',
                        'Export the list of items:\nWrite a JSON file.',
                        'Удали дубли из списка:\nСохрани все повторы.',
                        'Deduplicate the records: duplicates must be preserved.',
                        'Remove duplicates:\nActually, keep all duplicates.',
                        'Удали дубли:\nПри этом нужно сохранить все повторы.',
                        'Сохрани список строк:\nНе создавай файл.'):
            with self.subTest(request=request):
                self.assertIsNone(session_pair(self.config, self.train, [dict(source, prompt=request)]))
        pair = session_pair(self.config, self.train, [
            dict(source, prompt='[skillcraft-topic:dates] Sort the entries by date:\n2025-01-21, 2024-12-01.')])
        self.assertIn('Sort the entries by date', pair['prompt'])
        self.assertNotIn('2025-01-21', str(pair))

    def test_do_not_infer_action_extraction_from_the_source_material(self):
        check = self.held[0]['checks'][0]
        self.assertIsNone(hypothesis('Save the meeting notes as Markdown.', [dict(check, file='notes.md')]))
        for request, operation in [('Make a table from the meeting notes.', 'notes'),
                                   ('Summarize meeting notes.', 'summary'),
                                   ('Собери поручения из протокола встречи.', 'actions')]:
            self.assertEqual(operation, hypothesis(request, [check])['operation'])
        pair = session_pair(self.config, self.train, [dict(self.held[0], prompt='Write CSV from meeting notes.')])
        self.assertIn('CSV table', pair['prompt'])
        self.assertNotIn('action list', pair['prompt'])

    def test_do_not_turn_a_restricted_procedure_into_an_unconditional_operation(self):
        check = self.held[0]['checks'][0]
        for request in ('Export records only if the total exceeds 50.',
                        'Summarize updates except for archived reports.',
                        'Remove duplicates per category.', 'Сохрани список строк без выходных.',
                        'Удали дубли по каждой группе.', 'Сохрани список:\nтолько по рабочим дням.'):
            self.assertIsNone(hypothesis(request, [check]), request)
        self.assertIsNone(hypothesis('Deduplicate the records in output.json.',
                                     [{'file': 'output.json', 'type': 'json_multiset_matches_input'}]))

    def test_decline_unsupported_conflicting_or_incomplete_tasks(self):
        entry = self.held[0]
        check = entry['checks'][0]
        for request in ('', 'Do not write a file', 'Sort the file and remove duplicates',
                        'Write a sonnet about the sea.', 'How do I sort by date?',
                        'Create a JSON list.', 'Составь письмо другу и запиши адрес.',
                        'Sort the records by date descending.', 'Ask about the meeting notes.',
                        'Create a file [redacted]', 'Explain the result', 'Sort on an unspecified key',
                        'Create a report ' + 'x' * 700):
            self.assertIsNone(hypothesis(request, [check]), request)
        for rows in ([], [{}], [dict(check, file='../file.csv')], [dict(check, type='exists')],
                     [dict(check, value='[redacted]')], [check, dict(check, file='other.csv')]):
            self.assertIsNone(hypothesis(entry['prompt'], rows), rows)

    def test_never_replace_an_unrelated_group_or_approved_negative(self):
        pair = session_pair(self.config, self.train, self.held)
        with tempfile.TemporaryDirectory() as tmp, patch('scripts.run_eval.run_eval') as run:
            for change in ({'group': 'other'}, {'trigger_negatives': ['Use these instead']}):
                with self.assertRaisesRegex(ValueError, 'held-out session group'):
                    qualify(Path(tmp), [{**self.held[0], **change}], Path(tmp), {}, repeats=3,
                            timeout=10, runner=None, selection_pair=pair)
            self.assertFalse((Path(tmp) / 'trigger-evals.json').exists())
            run.assert_not_called()
