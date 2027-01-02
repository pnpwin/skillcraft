"""Independent, prospective examples for controlled comparison. No provider calls."""
import json
import time
from unittest.mock import patch

from scripts import learning, learning_followup, learning_tasks
from tests.test_learning_followup import FollowupFixture

REQUEST = 'Sort these invoice labels and return one line: willow, ash, elm.'
ANSWER = 'ash, elm, willow'


class SampleFixture(FollowupFixture):
    def assess(self, **kw):
        # Inspect the selection before the scheduled comparison can consume it.
        with patch('scripts.learning_followup_replay.run_pending', return_value='idle'):
            return super().assess(**kw)

    def open_window(self, **kw):
        self.publish(**kw)
        self.assess()
        self.window, = self.opened()
        self.inventory = learning.source_inventory(self.config)
        while time.time_ns() // 1_000_000 <= self.window['opened_ms']:
            time.sleep(.001)

    def send(self, session, prompt=REQUEST, *, client='codex_cli', answer=ANSWER, turn='first',
             start=True, snapshot=True, profile=None, target=None, events=None, send_user=True):
        harness = 'codex' if client.startswith('codex') else client
        key = self.project, harness, session, turn
        if send_user:
            learning.observe(*key, 'user', prompt, [], target_turn=target, defer_feedback=True, hermes_home=profile)
        facts = {'client': client, 'reads': self.inventory if snapshot else []}
        if start is not None:
            facts['fresh_session_ms'] = time.time_ns() // 1_000_000 if start is True else start
        learning.observe(*key, 'assistant', answer, self.inventory, hermes_home=profile,
                         capture_facts={'journal': facts}, tool_events=events or [])

    def status(self):
        with learning.connection(self.config) as db:
            return learning_followup.status(db, self.config)

    def entered(self, *, assessment=False):
        with learning.connection(self.config) as db:
            return [(row['session'], row['turn']) for row in learning_tasks._entries(
                db, self.config, for_dispatch=True, assessment=assessment)]


class SampleTests(SampleFixture):
    def test_retained_quote_beyond_preview_withholds_its_later_turn(self):
        from scripts import learning_worker

        self.rules['permissions'] = {'capture': True}
        self.enable()
        self.open_window()
        self.send('chosen')
        self.assertEqual(self.assess()['ready'], 1)
        filler = 'A line about colors and shapes. ' * 26
        quote = 'Use the earlier chart with ASH / ELM / WILLOW.'
        for role, table in [('user', 'task_prompts'), ('assistant', 'task_answers')]:
            with self.subTest(role=role):
                prompt = filler + quote if role == 'user' else 'Repeat the results in the long account.'
                answer = filler + quote if role == 'assistant' else 'Done.'
                self.send(role, prompt, answer=answer, start=None)
                self.send(role, 'Return the middle label in the chart.', turn='later', answer='elm', start=None)
                with learning.connection(self.config) as db:
                    row = db.execute(f"""SELECT m.excerpt,t.excerpt FROM messages m JOIN {table} t ON t.seq=m.seq
                                         WHERE m.session=? AND m.role=?""", (role, role)).fetchone()
                    self.assertNotIn('ASH', row[0])
                    self.assertIn('ASH', row[1])
                    note = dict(id=1, session=role, harness='codex', turn='later', case_id=None,
                                independent=None, note='Correction: the answer should be a plain list.')
                    self.assertEqual(learning_worker._scheduled_training_evidence(self.config, db, [note]), [])
                self.assertEqual(self.entered(), [])
        self.send('independent', filler + 'Which color is last in red, blue?', answer='blue', start=None)
        self.assertEqual(self.entered(), [('independent', 'first')])
        self.assertEqual(len(self.entered(assessment=True)), 6)

    def test_new_protected_case_during_selection_cancels_the_transition(self):
        from unittest.mock import patch
        from scripts import learning_followup_samples as samples, learning_observations

        self.open_window()
        self.send('ready')
        original = samples.request
        case = dict(id='new', group='other', protect=True, prompt=REQUEST, checks=[], expectations=['Sorted.'])

        def protect(*args, **kwargs):
            text = original(*args, **kwargs)
            with learning.connection(self.config) as writer:
                learning_observations.save_protected_cases(writer, 'ledger', self.window['version'], [case])
                writer.commit()
            return text

        with patch.object(samples, 'request', side_effect=protect):
            self.assess()
        self.assertEqual(self.status()['ready'], 0)
        self.assertEqual(self.assess()['ready'], 0)

    def test_edit_to_selected_text_during_selection_cancels_the_transition(self):
        from unittest.mock import patch
        from scripts import learning_followup_samples as samples

        self.open_window()
        self.send('ready')
        original = samples.request

        def edit(*args, **kwargs):
            text = original(*args, **kwargs)
            with learning.connection(self.config) as writer:
                writer.execute("UPDATE messages SET excerpt='Changed' WHERE role='user'")
                writer.commit()
            return text

        with patch.object(samples, 'request', side_effect=edit):
            self.assess()
        self.assertEqual(self.status()['ready'], 0)
        self.assertEqual(self.assess()['ready'], 0)

    def test_other_journal_activity_during_selection_does_not_cancel_a_valid_task(self):
        self._concurrent_activity(1)

    def test_two_terminal_journal_commits_do_not_cancel_a_valid_task(self):
        self._concurrent_activity(2)

    def test_repeated_journal_changes_defer_until_a_stable_view(self):
        self._concurrent_activity(3)

    def _concurrent_activity(self, changes):
        from unittest.mock import patch
        from scripts import learning_followup_samples as samples

        self.open_window()
        self.send('ready')
        original = samples.request
        writes = []

        def append(*args, **kwargs):
            text = original(*args, **kwargs)
            if len(writes) < changes:
                writes.append(str(len(writes)))
                learning.observe(self.project, 'codex', 'other', writes[-1], 'user', 'Unrelated activity.', [])
            return text

        with patch.object(samples, 'request', side_effect=append):
            report = self.assess()
        self.assertEqual(len(writes), changes)
        self.assertEqual(report['status'], 'deferred' if changes == 3 else 'observed')
        self.assertEqual(self.status()['ready'], 0 if changes == 3 else 1)
        self.assertEqual(self.assess()['ready'], 1)

    def test_instruction_referring_to_unavailable_inputs_is_not_a_text_task(self):
        self.open_window()
        missing = ['Sort the records in ledger.csv: ascending by amount.',
                   'Summarize our conversation: hello',
                   'Translate the last message from our other chat: into French.',
                   'Rewrite the text from our last conversation: keep its tone.',
                   'Переведи последнее сообщение из нашего чата: на английский.']
        for i, prompt in enumerate(missing):
            self.send(f'missing-{i}', prompt, answer='Please provide the missing text.')
        self.send('real', 'Отсортируй названия: ясень, клён.', answer='клён, ясень')
        self.assertEqual(self.assess()['exclusions'], {'not_self_contained': len(missing)})
        with learning.connection(self.config) as db:
            tasks = db.execute("""SELECT m.session FROM followup_samples s JOIN outcome_attempts a ON a.id=s.attempt
                                  JOIN messages m ON m.seq=a.user_seq WHERE s.status='ready'""").fetchall()
            self.assertEqual([r[0] for r in tasks], ['real'])

    def test_quote_in_either_role_excludes_later_turns_in_the_same_session(self):
        from scripts import learning_history as history

        self.open_window()
        self.send('chosen')
        self.assertEqual(self.assess()['ready'], 1)
        for role in ('user', 'assistant'):
            prompt = 'Please reverse this result: ASH / ELM / WILLOW' if role == 'user' else 'Repeat the results.'
            answer = 'Done.' if role == 'user' else 'The list is ASH / ELM / WILLOW.'
            self.send(role, prompt, answer=answer, start=None)
            self.send(role, 'Return the middle label in the chart.', turn='later', answer='elm', start=None)
            turns = [dict(id='quote', user=prompt, assistant=answer),
                     dict(id='later', user='Return the middle label in the chart.', assistant='elm')]
            sessions = [dict(session='import', harness='codex', history_profile='b' * 64, turns=turns)]
            with self.subTest(role=role):
                self.assertEqual(self.entered(), [])
                with learning.connection(self.config) as db:
                    observations, _ = history._observations_for(self.config, db, sessions, ['later'], True)
                    self.assertEqual(observations, [])
                    self.assertEqual(history._repeated_evidence(self.config, db, sessions, ['later']), [])
        self.assertEqual(len(self.entered(assessment=True)), 5)

    def test_waiting_copies_stay_out_of_reflect_after_selection(self):
        self.open_window()
        self.send('held', 'Please ' + REQUEST)
        self.send('batch', 'Kindly ' + REQUEST, answer='wrong order')
        self.send('control', 'Sort these animals: hare, fox.', answer='fox, hare')
        self.assertEqual(self.assess()['exclusions'], {'already_selected': 2})
        self.send('after', 'Can you ' + REQUEST, answer='different response')
        self.send('after', 'Return the second item.', turn='later', start=None, answer='elm')
        self.assertEqual(self.status()['exclusions'], {'already_selected': 3, 'not_a_new_session': 1})
        self.assertEqual(len(self.entered(assessment=True)), 5)
        self.assertEqual(self.entered(), [('control', 'first')])
        self.rules.update(ab_before_apply=False, followup_comparisons=False)
        self.enable()
        self.assertEqual(self.entered(), [('control', 'first')])
        with learning.connection(self.config) as db:
            group, = learning_tasks.plan(db, self.config)
            rows = learning_tasks.validate(db, self.config, group['rows'], for_dispatch=True)
            self.assertEqual([r['session'] for r in rows], ['control'])

    def test_copy_in_earlier_history_turn_excludes_later_examples(self):
        from scripts import learning_history as history

        self.open_window()
        self.send('held', 'Please ' + REQUEST)
        self.assertEqual(self.assess()['ready'], 1)
        sessions = [
            dict(session=name, harness='codex', history_profile='a' * 64, turns=[
                dict(id=name + '-first', user=prompt, assistant='A different answer.'),
                dict(id=name, user='Return the middle label.', assistant='elm')])
            for name, prompt in [('copy', 'Kindly ' + REQUEST), ('quoted', f'Earlier task: «Kindly {REQUEST}»'),
                                 ('role', f'User: Kindly {REQUEST}\nAssistant: Another response.'),
                                 ('reply', f'Reply to "Kindly {REQUEST}".'),
                                 ('block', f'> Kindly {REQUEST}'),
                                 ('line', f'First request:\nKindly {REQUEST}\nEnd of request.'),
                                 ('other', 'Sort these values: 1, 2.')]]
        with learning.connection(self.config) as db:
            selected = [s['session'] for s in sessions]
            rows, _ = history._observations_for(self.config, db, sessions, selected, True)
            self.assertEqual([r['feedback_turn'] for r in rows], ['other'])
            repeated = history._repeated_evidence(self.config, db, sessions, selected)
            self.assertEqual([r['turn'] for r in repeated], ['other'])

    def test_json_log_decodes_the_envelope_separately_from_the_selector(self):
        from scripts.learning_followup_holdout import protected

        self.open_window()
        self.send('held', 'Please extract field code from JSON: {"code":"A"}', answer='A')
        self.assertEqual(self.assess()['ready'], 1)
        with learning.connection(self.config) as db:
            held = protected(db)
            for name in ('code', r'"c\u006fde"'):
                log = 'Log\nUser: Kindly extract field ' + name + ' from JSON: {"code":"A"}\nAssistant: B'
                self.assertTrue(held('codex', None, [json.dumps(log)]))
                self.assertTrue(held('codex', None, [json.dumps({'log': log})]))
            other = r'Kindly extract field "c\\u006fde" from JSON: {"c\\u006fde":"A"}'
            self.assertFalse(held('codex', None, [json.dumps({'log': other})]))

    def test_json_holdout_does_not_decode_a_literal_field_twice(self):
        from scripts.learning_followup_holdout import protected

        self.open_window()
        self.send('held', 'Extract field a from JSON: {"a":1}', answer='1')
        self.assertEqual(self.assess()['ready'], 1)
        with learning.connection(self.config) as db:
            held = protected(db)
            self.assertTrue(held('codex', 'alias', [r'Extract field "\u0061" from JSON: {"a":1}']))
            self.assertFalse(held('codex', 'other', [r'Extract field "\\u0061" from JSON: {"\\u0061":1}']))

    def test_history_boundaries_preserve_the_complete_literal_input(self):
        from scripts.learning_followup_holdout import protected

        self.open_window()
        request = 'Count characters in this text: I’m ready'
        self.send('held', 'Please ' + request, answer='9')
        self.assertEqual(self.assess()['ready'], 1)
        with learning.connection(self.config) as db:
            blocked = protected(db)
            self.assertTrue(blocked('codex', 'quote', [f'Earlier task: ‘Kindly {request}’']))
            self.assertTrue(blocked('codex', 'list', [f'List the errors in the earlier task: «Kindly {request}»']))
            self.assertFalse(blocked('codex', 'line', [f'Kindly {request}\nfor more']))
            self.assertFalse(blocked('codex', 'data', [f'Kindly {request}\nopen']))
            self.assertFalse(blocked('codex', 'wrapped', [f'Kindly\n{request}\nopen']))
            self.assertFalse(blocked('codex', 'label', [f'> Kindly {request}\n> Assistant: blue']))
            self.assertFalse(blocked('codex', 'role', [f'User: Kindly {request}\nblue\nAssistant: 12']))
            self.assertFalse(blocked('codex', 'space', ['Kindly ' + request.replace('ready', ' ready')]))

    def test_multiline_transcript_preserves_a_complete_request(self):
        from scripts.learning_followup_holdout import protected

        self.open_window()
        request = 'Count characters in this text: red\nblue'
        self.send('held', 'Please ' + request, answer='8')
        self.assertEqual(self.assess()['ready'], 1)
        with learning.connection(self.config) as db:
            blocked = protected(db)
            self.assertTrue(blocked('codex', 'user', [f'User: Kindly {request}\nAssistant: 7']))
            self.assertTrue(blocked('codex', 'block', ['> Kindly Count characters in this text: red\n> blue']))
            self.assertFalse(blocked('codex', 'other', [f'User: Kindly {request}berry\nAssistant: 13']))

    def test_select_one_pending_task_without_withholding_the_rest_of_learning(self):
        self.open_window()
        self.send('first')
        self.send('second', 'Sort these animals: hare, fox.', answer='fox, hare')
        status = self.assess()
        self.assertEqual(status['ready'], 1)
        self.assertEqual(status['exclusions'], {'already_selected': 1})
        self.send('third', 'Sort these colors: red, blue.', answer='blue, red')
        self.assertEqual(self.status()['reserved'], 0)
        self.assertEqual(self.assess()['exclusions'], {'already_selected': 2})
        self.assertEqual(set(self.entered()), {('second', 'first'), ('third', 'first')})
        self.assertEqual(len(self.entered(assessment=True)), 3)

    def test_note_and_later_imported_turn_cannot_disclose_the_chosen_task(self):
        from scripts import learning_history as history, learning_worker

        self.open_window()
        self.send('chosen')
        self.send('echo', 'Use the previous output “ASH / ELM / WILLOW” to make a chart.', start=None)
        self.send('control', 'Sort these new labels: hawk, dove.', answer='dove, hawk', start=None)
        self.assertEqual(self.assess()['ready'], 1)
        with learning.connection(self.config) as db:
            notes = [dict(id=i, harness='codex', session=s, turn='first', case_id=None, independent=None,
                          note='Correction: the answer should be a plain list.') for i, s in enumerate(('echo', 'control'))]
            self.assertEqual(learning_worker._scheduled_training_evidence(self.config, db, notes), notes[1:])
            turns = [
                dict(id='copy', user=REQUEST.upper(), assistant=ANSWER),
                dict(id='next', user='Reverse this result.', assistant='Done.'),
                dict(id='later', user='Return the middle label.', assistant='elm'),
                dict(id='new', user='List the letters in a vowel pair.', assistant='a, e')]
            sessions = [dict(session=s, harness='codex', history_profile='a' * 64, turns=items)
                        for s, items in [('import', turns[:3]), ('other', turns[3:])]]
            subset = ['later', 'new']
            observations, _ = history._observations_for(self.config, db, sessions, subset, True)
            self.assertEqual([o['feedback_turn'] for o in observations], ['new'])
            self.assertEqual([e['turn'] for e in history._repeated_evidence(self.config, db, sessions, subset)], ['new'])

    def test_select_once_and_preserve_assessment(self):
        self.open_window()
        self.send('fresh')
        self.assertEqual(self.entered(), [])
        self.assertEqual(self.entered(assessment=True), [('fresh', 'first')])
        self.assertEqual(self.status().get('reserved'), 1)
        self.send('fresh')
        self.assertEqual(self.assess().get('ready'), 1)
        self.assertEqual(self.assess().get('ready'), 1)
        with learning.connection(self.config) as db:
            a = db.execute('SELECT * FROM outcome_attempts').fetchone()
            rows = db.execute('SELECT * FROM followup_samples').fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['attempt'], a['id'])
            self.assertEqual(rows[0]['publication_id'], self.window['publication_id'])
            self.assertEqual(a['duplicates'], 1)
            self.assertNotIn('willow', json.dumps([dict(rows[0]), self.status()]))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM protected_session_cases').fetchone()[0], 0)

    def test_active_permission_uses_the_same_rules_for_local_clients(self):
        self.open_window(new=True)
        for client in ('codex_cli', 'codex_desktop', 'opencode'):
            self.send(client, REQUEST + ' Tag ' + client, client=client)
        self.assertEqual(len(self.entered(assessment=True)), 3)
        self.assertEqual(self.entered(), [])
        self.assertEqual(self.assess().get('ready'), 3)

    def test_time_provenance_overlap_and_unsafe_tasks_remain_observations(self):
        learning.observe(self.project, 'codex', 'early', 'first', 'user', REQUEST, [])
        self.open_window()
        self.send('early', send_user=False)
        self.send('same', REQUEST.upper())
        self.send('no-proof', REQUEST + ' A.', start=None)
        self.send('old', REQUEST + ' B.', start=self.window['opened_ms'])
        self.send('future', REQUEST + ' C.', start=time.time_ns() // 1_000_000 + 60000)
        self.send('resume', REQUEST + ' D.', turn='other', start=None)
        self.send('resume', REQUEST + ' E.')
        self.send('inferred', REQUEST + ' F.', snapshot=False)
        self.send('ambiguous', REQUEST + ' G.', client='codex')
        self.send('long', REQUEST + ' X' * 400)
        self.send('external', 'Send the next report to the recipients in the shared file.')
        self.send('file', 'Sort the rows from ledger.csv and write the result to output.txt.')
        self.send('context', 'Continue where we left off.')
        self.send('masked', 'Sort the following contacts: fixture@example.invalid, willow.')
        status = self.assess()
        self.assertEqual(status.get('ready'), 0)
        self.assertEqual(sum(status['exclusions'].values()), 14)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outcome_attempts WHERE state='completed'").fetchone()[0], 14)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 28)

    def test_different_input_after_replacement_keeps_the_old_task_held(self):
        self.open_window()
        self.send('held', 'Sort these values: -42, 16, 8.')
        self.assertEqual(self.assess()['ready'], 1)
        self.open_window(uid='second')
        self.send('copy', 'Sort these values: -42, 16, 8.')
        self.send('different', 'Sort these values: 42, 16, 8.')
        report = self.assess()
        self.assertEqual(report['ready'], 1)
        self.assertEqual(report['exclusions'], {'overlap': 1})
        self.assertEqual(self.entered(), [])
        self.assertEqual(len(self.entered(assessment=True)), 3)

    def test_missing_earlier_input_keeps_the_word_key_exclusion(self):
        self.open_window()
        self.send('old', 'Return the exact text: Title', start=None)
        with learning.connection(self.config) as db:
            db.execute("UPDATE messages SET excerpt=NULL WHERE role='user' AND session='old'")
        self.send('next', 'Return the exact text: TITLE')
        report = self.assess()
        self.assertEqual(report['ready'], 0)
        self.assertEqual(report['exclusions']['overlap'], 1)

    def test_earlier_full_prompt_and_literal_data_take_precedence_over_the_preview(self):
        from scripts.learning_observations import LEGACY_EXCERPT_LIMIT

        self.rules['permissions'] = {'capture': True}
        self.enable()
        self.inventory = learning.source_inventory(self.config)
        earlier = 'Please ' * (LEGACY_EXCERPT_LIMIT // len('Please ') + 1)
        self.send('ordinary', earlier + 'Return the exact text: Title')
        self.assertEqual(self.entered(), [('ordinary', 'first')])
        self.open_window()
        self.send('copy', 'Kindly return the exact text: Title')
        self.send('other', 'Kindly return the exact text: TITLE')
        self.assertEqual(self.assess()['ready'], 1)
        with learning.connection(self.config) as db:
            kept, = db.execute("""SELECT m.session FROM followup_samples s
                                  JOIN outcome_attempts a ON s.attempt=a.id
                                  JOIN messages m ON m.seq=a.user_seq WHERE s.status='ready'""")
            self.assertEqual(kept[0], 'other')

    def test_a_partial_preview_cannot_supply_a_shorter_ordinary_request(self):
        from scripts.learning_observations import LEGACY_EXCERPT_LIMIT

        self.inventory = learning.source_inventory(self.config)
        original = 'Please Return the exact text: '.ljust(LEGACY_EXCERPT_LIMIT, 'x')
        self.send('ordinary', original + 'y')
        self.assertEqual(self.entered(), [])
        self.open_window()
        self.send('different', original.removeprefix('Please '))
        self.assertEqual(self.assess()['ready'], 1)

    def test_completed_input_counts_even_when_only_an_answer_preview_remains(self):
        from scripts.learning_observations import LEGACY_EXCERPT_LIMIT

        self.inventory = learning.source_inventory(self.config)
        prompt = 'Sort these values: 42, 16, 8.'
        self.send('ordinary', 'Please ' + prompt, answer='x' * (LEGACY_EXCERPT_LIMIT + 1))
        self.assertEqual(self.entered(), [])
        self.open_window()
        self.send('copy', prompt)
        self.assertEqual(self.assess()['ready'], 0)
        self.send('different', 'Sort these values: -42, 16, 8.')
        self.assertEqual(self.assess()['ready'], 1)

    def test_blank_reply_cannot_establish_a_completed_training_turn(self):
        self.inventory = learning.source_inventory(self.config)
        self.send('ordinary', 'Please ' + REQUEST, answer='')
        self.assertEqual(self.entered(), [])
        self.open_window()
        self.send('different', REQUEST)
        self.assertEqual(self.assess()['ready'], 1)

    def test_ordinary_request_uses_the_same_field_identity_as_a_trial(self):
        self.inventory = learning.source_inventory(self.config)
        data = '{"part": 23, "Part": 23}'
        self.send('ordinary', 'Extract field part from JSON: ' + data)
        self.open_window()
        self.send('copy', r'Extract field "\u0070art" from JSON: ' + data)
        self.assertEqual(self.assess()['ready'], 0)
        self.send('other', 'Extract field Part from JSON: ' + data)
        self.assertEqual(self.assess()['ready'], 1)

    def test_worker_checks_more_than_the_first_matching_word_key(self):
        self.inventory = learning.source_inventory(self.config)
        self.send('one', 'Return the exact text: Title')
        self.send('two', 'Return the exact text: TITLE')
        self.open_window()
        self.send('copy', 'Return the exact text: TITLE')
        self.assertEqual(self.assess()['ready'], 0)
        self.send('new', 'Return the exact text: title')
        self.assertEqual(self.assess()['ready'], 1)

    def test_selected_copies_and_followups_stay_out_of_training(self):
        self.open_window()
        self.send('chosen')
        self.send('chosen', 'Correction: the last two labels belong in the opposite order.', turn='reply',
                  target='first', start=None, answer='I corrected the order.')
        self.send('copy', REQUEST.upper(), start=None)
        self.send('continuation', 'Use the previous output “ASH / ELM / WILLOW” to make a chart.', start=None)
        self.send('other', 'List three bird names in order: duck, dove, dove.', answer='dove dove duck', start=None)
        self.assertEqual(self.entered(), [('other', 'first')])
        self.assertEqual(self.assess().get('ready'), 1)
        self.rules.pop('followup_comparisons')
        self.enable()
        self.assertFalse(self.status()['enabled'])
        self.assertEqual(self.entered(), [('other', 'first')])
        with learning.connection(self.config) as db:
            self.assertTrue(db.execute("SELECT 1 FROM outcome_events WHERE origin='feedback'").fetchone())

    def test_renewal_and_new_versions_do_not_adopt_selected_work(self):
        self.open_window()
        self.send('one')
        self.assertEqual(self.assess().get('ready'), 1)
        self.enable()
        self.assertEqual(self.assess().get('ready'), 0)
        self.open_window(uid='next')
        self.send('copied')
        self.assertEqual(self.assess().get('ready'), 0)
        self.assertEqual(self.entered(), [])
        self.send('new', 'Sort the following fruit: peach, pear, apple.', answer='apple, peach, pear')
        self.assertEqual(self.assess().get('ready'), 1)

    def test_rejected_reservation_does_not_hide_an_independent_task_in_the_same_batch(self):
        self.open_window()
        self.send('edited')
        self.send('other', 'Sort these colors: white, red.', answer='red, white')
        with learning.connection(self.config) as db:
            db.execute("UPDATE messages SET excerpt='Other task' WHERE role='user' AND session='edited'")
        report = self.assess()
        self.assertEqual(report['ready'], 1)
        self.assertEqual(report['exclusions'], {'unavailable_or_protected': 1})

    def test_quoted_request_inside_another_instruction_is_not_independent(self):
        self.open_window()
        self.send('original')
        self.send('copy', f'Return the answer to this request: “{REQUEST}”', client='opencode')
        self.assertEqual(self.assess()['ready'], 1)

    def test_tampered_or_stale_inputs_never_become_ready(self):
        self.open_window()
        self.send('changed')
        with learning.connection(self.config) as db:
            db.execute("UPDATE messages SET excerpt='Sort the letters: d, a.' WHERE role='user'")
        self.assertEqual(self.assess().get('ready'), 0)
        self.send('live', 'Sort the labels: West, East.', answer='East, West')
        self.assertEqual(self.assess().get('ready'), 1)
        self.manifest.write_text(self.manifest.read_text() + 'Manually edited.\n')
        self.assertEqual(self.assess().get('ready'), 0)
        self.assertEqual(self.opened(), [])


class ProfileSampleTests(SampleFixture):
    def _import_correction(self, profile, name, reference, *, automatic=True):
        for turn, prompt, answer, target in [
                ('quote', reference, 'Done.', None),
                ('later', 'Return the middle label in the chart.', 'elm', None),
                ('feedback', 'Correction: the answer should be a plain list.', 'OK.', 'later')]:
            self.send('shared', prompt, client='hermes', profile=profile, turn=name + turn, answer=answer,
                      target=name + target if target else None, start=None)
            result = self.sync(profile, session='shared' if automatic else None, automatic=automatic)
        self.assertEqual(result['imported'], 1)
        self.assertEqual(result['observations'], 1)

    def test_import_while_source_turn_is_unfinished_disqualifies_unverified_task(self):
        self._overlapping_import(automatic=True)

    def test_manual_import_while_source_turn_is_unfinished(self):
        self._overlapping_import(automatic=False)

    def _overlapping_import(self, *, automatic):
        profile = self.enroll()
        self.open_window()
        started = time.time_ns() // 1_000_000
        learning.observe(self.project, 'codex', 'chosen', 'first', 'user', REQUEST, [], defer_feedback=True)
        self._import_correction(profile, 'during', 'Copy of the prompt: ' + REQUEST, automatic=automatic)
        self.send('chosen', send_user=False, start=started)
        self.assertEqual(self.assess()['ready'], 0)
        self.send('fresh', 'Sort these colors: white, red.', answer='red, white')
        self.assertEqual(self.assess()['ready'], 1)

    def test_same_native_session_and_distinct_profile_turns_stay_independent(self):
        from scripts import learning_worker
        from scripts.learning_reflection import _without_holdout

        held, control = self.enroll(), self.enroll('second')
        self.open_window()
        self.send('chosen')
        self.assertEqual(self.assess()['ready'], 1)
        self._import_correction(held, 'held-', 'Use the earlier chart with ASH / ELM / WILLOW.')
        self._import_correction(control, 'ordinary-', 'Make a chart of seasonal colors.')
        with learning.connection(self.config) as db:
            rows = db.execute("SELECT * FROM evidence WHERE session='shared'").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual([r['turn'] for r in learning_worker._scheduled_training_evidence(self.config, db, rows)],
                             ['ordinary-later'])
            rows = db.execute("SELECT * FROM observations WHERE session='shared'").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual([r['turn'] for r in _without_holdout(db, rows, [])], ['ordinary-later'])
            from scripts import learning_history as history

            for name in ('ordinary-', 'held-'):
                for native in (True, False):
                    key = name + 'later'
                    turn = dict(id=key if native else 'archived', user='Return the middle label in the chart.',
                                assistant='elm', live_turn=None if native else key)
                    sessions = [dict(session='shared', harness='hermes', history_profile='b' * 64, turns=[turn])]
                    selected = [turn['id']]
                    expected = int(name == 'ordinary-')
                    with self.subTest(name=name, native=native):
                        rows, _ = history._observations_for(self.config, db, sessions, selected, True)
                        self.assertEqual(len(rows), expected)
                        self.assertEqual(len(history._repeated_evidence(self.config, db, sessions, selected)), expected)

    def test_duplicate_import_repairs_missing_link_without_new_observations(self):
        from unittest.mock import patch
        from scripts import learning_followup_holdout, learning_worker

        profile = self.enroll()
        self.open_window()
        self.send('chosen')
        self.assertEqual(self.assess()['ready'], 1)
        with patch.object(learning_followup_holdout, 'link_imported_sessions'):
            self._import_correction(profile, 'repeat-', 'Use the earlier chart with ASH / ELM / WILLOW.')
        repeated = self.sync(profile, session='shared')
        self.assertEqual((repeated['imported'], repeated['observations'], repeated['duplicates']), (0, 0, 1))
        with learning.connection(self.config) as db:
            evidence = db.execute("SELECT * FROM evidence WHERE session='shared'").fetchall()
            self.assertEqual(len(evidence), 1)
            self.assertEqual(learning_worker._scheduled_training_evidence(self.config, db, evidence), [])

    def test_import_withholds_correction_after_profile_only_quote(self):
        from scripts import learning_worker
        from scripts.learning_reflection import _without_holdout

        self.rules['permissions'] = {'capture': True}
        self.enable()
        profile = self.enroll()
        self.open_window()
        self.send('chosen')
        self.assertEqual(self.assess()['ready'], 1)
        filler = 'A line about colors and shapes. ' * 26
        quote = 'Use the earlier chart with ASH / ELM / WILLOW.'
        for role in ('user', 'assistant', 'manual', 'control'):
            with self.subTest(role=role):
                def deliver(turn, prompt, answer, target=None):
                    self.send(role, prompt, client='hermes', profile=profile, turn=turn,
                              answer=answer, target=target, start=None)
                    if role == 'manual':
                        return self.sync(profile, session=None, automatic=False)
                    return self.sync(profile, session=role)

                deliver('long', filler + (quote if role in ('user', 'manual') else 'Repeat the long account.'),
                        filler + (quote if role == 'assistant' else 'Done.'))
                deliver('later', 'Return the middle label in the chart.', 'elm')
                result = deliver('note', 'Correction: the answer should be a plain list.', 'OK.', 'later')
                self.assertEqual(result['imported'], 1)
                self.assertEqual(result['observations'], 1)
                with learning.connection(self.config) as db:
                    self.assertFalse(db.execute("""SELECT 1 FROM messages WHERE harness='hermes'
                                                AND (excerpt IS NOT NULL OR case_key IS NOT NULL)""").fetchone())
                    evidence = db.execute("SELECT * FROM evidence WHERE session=?", (role,)).fetchall()
                    observations = db.execute("SELECT * FROM observations WHERE session=?", (role,)).fetchall()
                    self.assertEqual(len(evidence), 1)
                    self.assertEqual(len(observations), 1)
                    self.assertEqual(len(learning_worker._scheduled_training_evidence(self.config, db, evidence)),
                                     int(role == 'control'))
                    self.assertEqual(len(_without_holdout(db, observations, [])), int(role == 'control'))
                    self.assertEqual(len(_without_holdout(db, observations, [], assessment=True)), 1)
        self.sync(profile, session='user')
        with learning.connection(self.config) as db:
            links = db.execute("SELECT session_id,attempt FROM followup_hermes_links").fetchall()
            self.assertEqual(len(links), 3)
            for row in links:
                for digest in row:
                    self.assertRegex(digest, r'^[0-9a-f]{64}$')
            db.execute("DELETE FROM messages WHERE session='chosen'")
            self.assertFalse(db.execute("SELECT 1 FROM followup_hermes_links").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM evidence WHERE harness='hermes'").fetchone()[0], 4)

    def test_withdrawal_of_earlier_profile_prevents_independence_claim(self):
        from unittest.mock import patch
        from scripts import learning_followup_hermes as hermes

        profile = self.enroll()
        self.inventory = learning.source_inventory(self.config)
        self.send('old', client='hermes', profile=profile)
        self.sync(profile, session='old')
        self.open_window()
        self.send('new', 'Sort these colors: white, red.', answer='red, white')
        original = hermes.independent_of_mirrors

        def withdraw(*args):
            self.assertTrue(original(*args))
            self.enroll(automatic=False)
            return True

        with patch.object(hermes, 'independent_of_mirrors', side_effect=withdraw) as read:
            self.assess()
            read.assert_called_once()
        self.assertEqual(self.status()['ready'], 0)

    def test_change_in_original_profile_before_shared_commit(self):
        from unittest.mock import patch
        from scripts import learning_followup_hermes as hermes

        profile = self.enroll()
        self.open_window()
        self.send('same', client='hermes', profile=profile)
        self.sync(profile)
        original = hermes.original_request

        def edit(*args, **kwargs):
            text = original(*args, **kwargs)
            self.assertEqual(text, REQUEST)
            with learning.connection(learning.config_for(self.project, hermes_home=profile)) as writer:
                writer.execute("UPDATE messages SET excerpt='Changed' WHERE role='user'")
                writer.commit()
            return text

        with patch.object(hermes, 'original_request', side_effect=edit) as read:
            self.assess()
            read.assert_called_once()
        self.assertEqual(self.status()['ready'], 0)
        self.assertEqual(self.assess()['ready'], 0)

    def test_restore_with_original_profile_identity_but_missing_attempt_cannot_prove_independence(self):
        import sqlite3
        from contextlib import closing

        profile = self.enroll()
        self.inventory = learning.source_inventory(self.config)
        self.send('earlier', 'Sort these colors: white, red.', client='hermes', profile=profile, answer='red, white')
        local = learning.config_for(self.project, hermes_home=profile)
        snapshot = self.enterContext(closing(sqlite3.connect(':memory:')))
        with learning.connection(local) as db:
            db.backup(snapshot)
        self._import_correction(profile, 'imported-', REQUEST, automatic=False)
        self.open_window()
        self.send('copy', REQUEST.upper())
        with closing(sqlite3.connect(local['state'] / 'journal.sqlite')) as db:
            snapshot.backup(db)
            self.assertEqual(db.execute('SELECT count(*) FROM outcome_attempts').fetchone()[0], 1)
        self.assertEqual(self.assess()['ready'], 0)
        with learning.connection(self.config) as db:
            total = db.execute("SELECT count(*) FROM outcome_attempts WHERE origin='hermes_mirror'").fetchone()[0]
            self.assertEqual(total, 4)

    def test_prior_manual_import_before_publication_prevents_replay(self):
        self._prior_manual_import(inside=False)

    def test_prior_manual_import_inside_window_prevents_replay(self):
        self._prior_manual_import(inside=True)

    def test_auto_sync_after_manual_import_cannot_redate_an_earlier_attempt(self):
        self._prior_manual_import(inside=False, sync_late=True)

    def _prior_manual_import(self, *, inside, sync_late=False):
        profile = self.enroll()
        if inside:
            self.open_window()
        else:
            self.inventory = learning.source_inventory(self.config)
        self._import_correction(profile, 'imported-', REQUEST, automatic=False)
        if not inside:
            self.open_window()
        with learning.connection(self.config) as db:
            self.assertTrue(db.execute("""SELECT 1 FROM outcome_attempts WHERE origin='hermes_mirror'
                                          AND user_seq IS NULL AND answer_seq IS NULL""").fetchone())
        self.send('copy', REQUEST.upper())
        if sync_late:
            self.sync(profile, session='shared')
            with learning.connection(self.config) as db:
                self.assertFalse(db.execute("""SELECT 1 FROM outcome_attempts WHERE origin='hermes_mirror'
                                               AND user_seq IS NULL""").fetchone())
        self.assertEqual(self.assess()['ready'], 0)
        self.send('other', 'Sort these colors: white, red.', answer='red, white')
        self.assertEqual(self.assess()['ready'], 1)

    def test_prior_auto_import_blocks_replay_in_codex(self):
        self._prior_auto_import('codex_cli')

    def test_prior_manual_import_can_confirm_different_punctuation(self):
        profile = self.enroll()
        self.inventory = learning.source_inventory(self.config)
        self._import_correction(profile, 'imported-', 'Count question marks in: Are you coming?', automatic=False)
        self.open_window()
        self.send('copy', 'Count question marks in: Are you coming?')
        self.assertEqual(self.assess()['ready'], 0)
        self.send('other', 'Count question marks in: Are you coming.')
        self.assertEqual(self.assess()['ready'], 1)

    def test_inconsistent_prior_handoff_cannot_make_a_copy_look_different(self):
        profile = self.enroll()
        self.inventory = learning.source_inventory(self.config)
        text = 'Sort these values: 42, 16, 8.'
        self._import_correction(profile, 'imported-', text, automatic=False)
        with learning.connection(learning.config_for(self.project, hermes_home=profile)) as db:
            changed = db.execute("UPDATE messages SET excerpt=? WHERE role='user' AND excerpt=?",
                                 (text.replace('42', '-42'), text))
            self.assertEqual(changed.rowcount, 1)
        self.open_window()
        self.send('copy', text)
        self.assertEqual(self.assess()['ready'], 0)

    def test_prior_auto_import_in_another_profile_can_confirm_different_signs(self):
        first, second = self.enroll(), self.enroll('second')
        self.inventory = learning.source_inventory(self.config)
        self.send('old', 'Sort these values: -42, 16, 8.', client='hermes', profile=first)
        self.sync(first, 'old')
        self.open_window()
        self.send('new', 'Sort these values: 42, 16, 8.', client='hermes', profile=second)
        self.sync(second, 'new')
        self.assertEqual(self.assess()['ready'], 1)
        with learning.connection(self.config) as db:
            self.assertFalse(db.execute("""SELECT 1 FROM messages WHERE harness='hermes'
                                           AND (excerpt IS NOT NULL OR case_key IS NOT NULL)""").fetchone())

    def test_prior_auto_import_blocks_replay_in_another_hermes_profile(self):
        self._prior_auto_import('hermes')

    def _prior_auto_import(self, client):
        old, other = self.enroll(), self.enroll('other')
        self.inventory = learning.source_inventory(self.config)
        self.send('old', client='hermes', profile=old)
        self.sync(old, session='old')
        self.open_window()
        self.send('copy', client=client, profile=other if client == 'hermes' else None)
        if client == 'hermes':
            self.sync(other, session='copy')
        self.assertEqual(self.assess()['ready'], 0)
        self.send('control', 'Sort these colors: white, red.', answer='red, white')
        self.assertEqual(self.assess()['ready'], 1)
        with learning.connection(self.config) as db:
            self.assertFalse(db.execute("""SELECT 1 FROM messages WHERE harness='hermes'
                                           AND (excerpt IS NOT NULL OR case_key IS NOT NULL)""").fetchone())
            self.assertEqual(db.execute("""SELECT count(*) FROM followup_samples
                                            WHERE status='excluded'""").fetchone()[0], 1)

    def test_native_session_metadata_requires_active_project_approval(self):
        profile = self.enroll()
        local = learning.config_for(self.project, hermes_home=profile)
        view = learning._hermes_view_inventory
        self.assertTrue(view(local, profile, 'first').get('followup_comparisons'))
        (self.state / 'enabled').unlink()
        self.assertNotIn('followup_comparisons', view(local, profile, 'second'))

    def test_prior_project_prompt_prevents_hermes_replay(self):
        profile = self.enroll()
        self.inventory = learning.source_inventory(self.config)
        self.send('early')
        self.open_window()
        self.send('same', REQUEST.upper(), client='hermes', profile=profile)
        self.sync(profile)
        self.assertEqual(self.assess()['exclusions'], {'overlap': 1})
        self.assertEqual(self.status()['ready'], 0)

    def test_earlier_project_transform_blocks_a_reworded_hermes_copy(self):
        profile = self.enroll()
        self.inventory = learning.source_inventory(self.config)
        self.send('ordinary', 'Could you ' + REQUEST)
        self.open_window()
        self.send('same', REQUEST, client='hermes', profile=profile)
        self.sync(profile)
        self.assertEqual(self.assess()['ready'], 0)

    def test_earlier_manual_import_blocks_reworded_request_without_sharing_text(self):
        profile = self.enroll()
        self.inventory = learning.source_inventory(self.config)
        self._import_correction(profile, 'imported-', 'Please ' + REQUEST, automatic=False)
        self.open_window()
        self.send('copy', REQUEST)
        self.assertEqual(self.assess()['ready'], 0)
        with learning.connection(self.config) as db:
            self.assertFalse(db.execute("SELECT 1 FROM messages WHERE harness='hermes'").fetchone())

    def test_same_profile_unimported_ordinary_input_is_checked_locally(self):
        profile = self.enroll()
        self.inventory = learning.source_inventory(self.config)
        self.send('private', 'Please ' + REQUEST, client='hermes', profile=profile)
        self.open_window()
        self.send('same', REQUEST, client='hermes', profile=profile)
        self.sync(profile)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM outcome_attempts").fetchone()[0], 1)
        self.assertEqual(self.assess()['ready'], 0)

    def test_withdrawal_between_profile_read_and_shared_commit(self):
        self._withdraw_before_result(ready=False)

    def test_withdrawal_before_confirming_a_ready_task(self):
        self._withdraw_before_result(ready=True)

    def _withdraw_before_result(self, *, ready):
        from unittest.mock import patch
        from scripts import learning_followup_hermes as hermes

        profile = self.enroll()
        self.open_window()
        self.send('same', client='hermes', profile=profile)
        self.sync(profile)
        if ready:
            self.assertEqual(self.assess()['ready'], 1)
        original = hermes.original_request

        def withdraw(*args, **kwargs):
            answer = original(*args, **kwargs)
            self.assertEqual(answer, REQUEST)
            self.enroll(automatic=False)
            return answer

        with patch.object(hermes, 'original_request', side_effect=withdraw) as read:
            status = self.assess()
            read.assert_called_once()
        self.assertFalse(status.get('ready'))
        if not ready:
            self.assertEqual(self.status()['ready'], 0)
        self.assertEqual(self.assess()['ready'], 0)

    def test_retry_uses_the_second_snapshot_of_both_journals(self):
        from unittest.mock import patch
        from scripts import learning_followup_hermes as hermes

        profile = self.enroll()
        self.open_window()
        self.send('same', client='hermes', profile=profile)
        self.sync(profile)
        original = hermes.original_request

        def append(*args, **kwargs):
            text = original(*args, **kwargs)
            if read.call_count == 1:
                for harness, home in [('hermes', profile), ('codex', None)]:
                    learning.observe(self.project, harness, 'other', 'later', 'user', 'Unrelated activity.', [],
                                     hermes_home=home)
            return text

        with patch.object(hermes, 'original_request', side_effect=append) as read:
            report = self.assess()
            self.assertEqual(read.call_count, 2)
        self.assertEqual(report.get('ready'), 1)

    def enroll(self, name='test', *, automatic=True):
        from types import SimpleNamespace
        profile = self.home / name
        profile.mkdir(mode=0o700, exist_ok=True)
        learning.enable_learning(SimpleNamespace(
            project=self.project, auto_import=automatic, preview_linked_roots=False,
            approve_linked_root=[], linked_roots_preview_sha256=None), profile)
        return profile

    def sync(self, profile, session='same', *, automatic=True):
        return learning.import_hermes(self.project, profile, completed_session=session, automatic=automatic)

    def test_import_only_reserves_once_and_never_copies_dialogue(self):
        profile = self.enroll()
        self.open_window()
        self.send('same', client='hermes', profile=profile)
        self.sync(profile, automatic=False)
        self.assertEqual(self.status()['reserved'], 0)
        self.sync(profile)
        self.sync(profile)
        self.assertEqual(self.status()['reserved'], 1)
        self.assertEqual(self.assess()['ready'], 1)
        with learning.connection(self.config) as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT case_key,excerpt FROM messages')],
                             [(None, None), (None, None)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM followup_samples").fetchone()[0], 1)
        self.enroll(automatic=False)
        self.enroll()
        self.assertEqual(self.assess()['ready'], 0)
        self.sync(profile)
        self.assertEqual(self.assess()['ready'], 0)

    def test_profile_reset_between_capture_and_sync_cannot_restore_an_old_approval(self):
        profile = self.enroll()
        self.open_window()
        self.send('same', client='hermes', profile=profile)
        self.enroll(automatic=False)
        self.enroll()
        self.sync(profile)
        self.assertEqual(self.assess()['ready'], 0)

    def test_changed_intro_and_answer_stay_held_after_hermes_import(self):
        from scripts.learning_profile import profile_context, profile_policy

        profile = self.enroll()
        self.open_window()
        self.send('held', 'Please ' + REQUEST, client='hermes', profile=profile)
        self.sync(profile, 'held')
        self.assertEqual(self.assess()['ready'], 1)
        for name, prompt in [('copy', 'Kindly ' + REQUEST), ('control', 'Sort these animals: hare, fox.')]:
            self.send(name, prompt, client='hermes', profile=profile, answer='fox, hare' if name == 'control' else 'elm')
            self.sync(profile, name)
        self.rules.update(ab_before_apply=False, followup_comparisons=False)
        self.enable()
        self.enroll()
        local = profile_policy(profile_context(self.project, profile))
        with learning.connection(local) as db:
            self.assertEqual(len(learning_tasks._entries(db, local, assessment=True)), 3)
            self.assertEqual([r['session'] for r in learning_tasks._entries(db, local)], ['control'])
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT count(excerpt) FROM messages').fetchone()[0], 0)

    def test_json_holdout_recognizes_the_decoded_selector_and_older_mirror_digest(self):
        from scripts.learning_followup_holdout import protected
        from scripts.learning_followup_samples import _request_parts
        from scripts.learning_journal import _digest
        from scripts.learning_profile import profile_context, profile_database

        profile = self.enroll()
        self.open_window()
        original = r'Extract field "c\u006fde" from JSON: {"code":"A"}'
        alias = 'Kindly extract field code from JSON: {"code":"A"}'
        self.send('held', 'Please ' + original, client='hermes', profile=profile, answer='A')
        self.sync(profile, 'held')
        self.assertEqual(self.assess()['ready'], 1)
        with learning.connection(self.config) as db:
            held = protected(db)
            self.assertTrue(held('codex', 'alias', [alias]))
            self.assertFalse(held('codex', 'other', ['Kindly extract field code from JSON: {"code":"B"}']))
            # The old mirror may be all that is available after a profile is withdrawn.
            legacy = _digest(_request_parts(original)[:2])
            db.execute("UPDATE followup_hermes_requests SET digest=?", (legacy,))
            self.assertTrue(protected(db)('codex', 'copy', ['Kindly ' + original]))
        local = profile_context(self.project, profile)
        with profile_database(local, scan_only=True) as db:
            self.assertTrue(protected(db, local)('hermes', 'local', [alias]))
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT digest FROM followup_hermes_requests").fetchone()[0], legacy)
        self.sync(profile, 'held')
        self.enroll(automatic=False)
        with learning.connection(self.config) as db:
            self.assertTrue(protected(db)('codex', 'reimported', [alias]))
            self.assertTrue(protected(db)('codex', 'same', ['Kindly ' + original]))
            self.assertEqual(db.execute("SELECT count(excerpt) FROM messages").fetchone()[0], 0)

    def test_hermes_holdout_tracks_only_retained_attempts_and_repairs_on_reimport(self):
        from scripts.learning_followup_holdout import protected
        from scripts.learning_profile import profile_context, profile_database

        profile = self.enroll()
        self.open_window()
        for session, prompt in [('held', 'Please ' + REQUEST), ('other', 'Sort these animals: hare, fox.')]:
            self.send(session, prompt, client='hermes', profile=profile, answer=session)
            self.sync(profile, session)
        self.assertEqual(self.assess()['ready'], 1)
        with learning.connection(self.config) as db:
            # One request survived selection. Model an older project mirror.
            (digest,), = db.execute("SELECT digest FROM followup_hermes_requests")
            self.assertRegex(digest, '^[0-9a-f]{64}$')
            db.execute("DROP TRIGGER followup_request_removed")
            db.execute("DROP TRIGGER followup_request_released")
            db.execute("DROP TABLE followup_hermes_requests")
        copy = 'Kindly ' + REQUEST
        local = profile_context(self.project, profile)
        with profile_database(local, scan_only=True) as db:
            self.assertTrue(protected(db, local)('hermes', 'new', [copy]))
        with learning.connection(self.config) as db:
            # Only the old fingerprints are available in the shared journal.
            blocked = protected(db)
            self.assertTrue(blocked('codex', 'new', [copy]))
            self.assertTrue(blocked('codex', 'later', [f'Earlier task: “{copy}”']))
            self.assertFalse(blocked('codex', 'different', [copy.replace('elm', 'oak')]))
        self.sync(profile, 'held')
        self.enroll(automatic=False)
        with learning.connection(self.config) as db:
            self.assertTrue(protected(db)('codex', 'new', [copy]))
            db.execute("DELETE FROM outcome_attempts WHERE id IN (SELECT attempt FROM followup_samples)")
            self.assertEqual(db.execute("SELECT count(*) FROM followup_hermes_requests").fetchone()[0], 0)

    def test_cross_profile_prompt_copy_is_not_a_second_trial(self):
        first, second = self.enroll(), self.enroll('second')
        self.open_window()
        for profile, prefix in ((first, 'Please '), (second, 'Kindly ')):
            self.send('same', prefix + REQUEST, client='hermes', profile=profile)
            self.sync(profile)
        report = self.assess()
        self.assertEqual(report['ready'], 1)
        self.assertEqual(sum(report['exclusions'].values()), 1)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute('SELECT count(excerpt) FROM messages').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM outcome_attempts').fetchone()[0], 2)

    def test_wrapped_prompt_across_clients_is_kept_out_of_training_and_replay(self):
        self.open_window()
        self.send('a', client='opencode')
        self.send('b', 'Please ' + REQUEST + ' Thanks!', client='codex_desktop')
        self.send('c', 'Sort these invoice labels and return one line: willow, ash, beech.', answer=ANSWER)
        self.assertEqual(self.assess()['ready'], 2)
        self.assertEqual(self.entered(), [])
        self.assertEqual(len(self.entered(assessment=True)), 3)

    def test_profile_collision_and_return_to_regular_reflect(self):
        from scripts.learning_profile import profile_context, profile_policy
        profiles = self.enroll(), self.enroll('second')
        self.open_window()
        for i, profile in enumerate(profiles):
            self.send('same', REQUEST + ' Tag ' + str(i), client='hermes', profile=profile)
            self.sync(profile)
        self.assertEqual(self.assess()['ready'], 2)
        self.rules.update(ab_before_apply=False, followup_comparisons=False)
        self.enable()
        self.enroll()
        config = profile_policy(profile_context(self.project, profiles[0]))
        self.assertIsNotNone(config)
        with learning.connection(config) as db:
            self.assertEqual(learning_tasks._entries(db, config), [])
            self.assertEqual(len(learning_tasks._entries(db, config, assessment=True)), 1)
