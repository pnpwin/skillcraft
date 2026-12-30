"""Versioned estimates use direct, independent evidence without granting publication."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
import unittest
from unittest.mock import patch

from scripts import learning, learning_outcomes
from scripts.learning_automation import automatic_policy
from scripts.utils import write_json
from tests import isolated_home


class AssessmentTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(isolated_home())
        self.enterContext(patch.object(learning, 'wake'))
        self.project = self.home / 'work'
        self.project.mkdir()
        for name in ('ledger', 'summary'):
            self.install(name)
        self.policy = automatic_policy('project', 'codex', 'test-model')
        self.automation = self.policy['automation']
        self.automation.update(auto_apply=False, periodic_review={'enabled': False})
        self.enable()

    def install(self, name, suffix=''):
        path = self.project / '.agents' / 'skills' / name
        path.mkdir(parents=True, exist_ok=True)
        (path / 'SKILL.md').write_text(
            f'---\nname: {name}\ndescription: Check supplied counts.\n---\n'
            f'Label the two counts Approved and Pending.\n{suffix}')
        return path

    def cli(self, command, profile=None, *options):
        out = StringIO()
        args = ['--hermes-home', str(profile)] if profile else []
        with redirect_stdout(out):
            self.assertEqual(learning.main([*args, command, str(self.project), *options]), 0)
        return json.loads(out.getvalue())

    def enable(self):
        write_json(self.project / learning.CONFIG, self.policy)
        self.cli('enable')
        self.config = learning.config_for(self.project)
        self.inventory = sorted(learning.source_inventory(self.config), key=lambda x: x['path'])

    def turn(self, turn, *, client='codex_cli', count=1, target=None, events=None, usage=None, profile=None,
             prompt='Show the two totals for the supplied account ledger.', answer='Approved 8, Pending 7.',
             session='session', task=None, timing=None):
        harness = 'codex' if client.startswith('codex') else client
        key = self.project, harness, session, turn
        learning.observe(*key, 'user', prompt, [], target_turn=target, defer_feedback=True, hermes_home=profile)
        learning.observe(*key, 'assistant', answer, self.inventory[:count], tool_events=events,
                         capture_facts={'journal': {'client': client, 'usage': usage or {}, 'task_id': task,
                                                    **(timing or {})}},
                         hermes_home=profile)

    def summary(self):
        with learning.connection(self.config) as db:
            return learning_outcomes.current_assessment(db, self.config)

    def test_reads_and_command_completion_do_not_establish_a_result(self):
        self.assertEqual(self.cli('status')['current_assessment']['versions'], [])
        event = {'id': 'calculation', 'tool': 'read', 'status': 'ok', 'completed': True}
        for client in ('codex_cli', 'codex_desktop', 'opencode', 'hermes'):
            profile = None
            if client == 'hermes':
                profile = self.home / 'hermes'
                profile.mkdir()
                self.cli('enable', profile)
            for _ in range(2):
                self.turn(client, client=client, answer='Approved 16, Pending 7.', events=[event], profile=profile)
                if profile:
                    learning.import_hermes(self.project, profile)
        with patch('scripts.runtime.run_model', side_effect=self.fail):
            result = self.cli('status')['current_assessment']
        self.assertEqual(len(result['versions']), 4)
        self.assertNotIn('Approved', json.dumps(result))
        self.assertNotIn(str(self.project), json.dumps(result))
        for row in result['versions']:
            self.assertEqual((row['loaded_tasks'], row['applied_tasks'], row['measured_tasks']), (1, 0, 0))
            self.assertEqual(row['follow_up'], 'monitor')
            self.assertIsNone(row['coverage']['rate'])
            self.assertIsNone(row['first_pass_rate']['interval'])
            self.assertIsNone(row['controlled_delta'])
            self.assertEqual(row['resources']['tool_calls']['total'], 1)
            self.assertIsNone(row['resources']['tokens']['total'])

    def test_follow_up_needs_direct_facts_and_does_not_act_on_a_judge_alone(self):
        from scripts import learning_journal

        self.opt_in()
        self.turn('first')
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge):
            self.assertEqual(self.pending()['results'], {'judged': 1})
        self.assertEqual(self.summary()['versions'][0]['follow_up'], 'monitor')
        self.turn('confirmed', count=0, target='first', prompt='I verified it works.')
        self.assertEqual(self.summary()['versions'][0]['follow_up'], 'keep')
        self.turn('another', answer='Approved 16, Pending 7.')
        with learning.connection(self.config) as db:
            attempt, = db.execute("SELECT id FROM outcome_attempts ORDER BY answer_seq DESC LIMIT 1").fetchone()
            learning_journal._event(db, attempt, learning_journal._digest('failed'), 'verdict',
                                    'artifact', 'failure', artifact='b' * 64)
            db.commit()
        result, = self.summary()['versions']
        self.assertEqual(result['follow_up'], 'improve')
        self.assertEqual(result['observed_problems'], 1)
        self.assertIsNone(result['controlled_delta'])

    def test_feedback_preserves_outcome_history_without_assuming_instruction_effect(self):
        self.turn('first', usage={'input_tokens': 60, 'output_tokens': 14})
        self.turn('feedback', count=0, target='first', prompt='I verified it works.')
        row, = self.summary()['versions']
        self.assertEqual(row['task_outcomes']['success'], 1)
        self.assertEqual(row['instruction_effects']['unknown'], 1)
        self.assertEqual(row['resources']['tokens']['total'], 74)
        for _ in range(2):
            self.turn('fix', target='first', prompt='Fix the second count.')
        self.turn('confirmed', count=0, target='fix', prompt='I verified it works.')
        report = self.summary()
        row, = report['versions']
        self.assertEqual((row['loaded_tasks'], row['first_pass']), (1, 0))
        self.assertEqual(row['task_outcomes']['corrected'], 1)
        self.assertEqual(row['resources']['tokens']['known_sum'], 74)
        self.assertIsNone(row['resources']['tokens']['total'])
        self.assertIsNone(row['controlled_delta'])

    def test_joint_feedback_and_an_unknown_snapshot_cannot_assign_success(self):
        self.turn('both', count=2)
        self.turn('ok', count=0, target='both', prompt='I verified it works.')
        self.inventory[1].pop('snapshot_hash')
        self.turn('partial', count=2)
        self.turn('ok2', count=0, target='partial', prompt='I verified it works.')
        rows = self.summary()['versions']
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row['measured_tasks'], 0)
            self.assertEqual(row['task_outcomes']['success'], 0)
            self.assertEqual(row['ambiguous_tasks'], row['loaded_tasks'])

    def opt_in(self, calls=25, size=1_000_000, *, harnesses=None):
        self.automation['benefit_judge'] = {'enabled': True, 'max_calls_24h': calls, 'max_input_bytes_24h': size}
        if harnesses:
            models = {'codex': 'test-model', 'hermes': 'fixture:test-model', 'opencode': 'fixture/test-model'}
            self.automation['harnesses'] = {name: {'model': models[name]} for name in harnesses}
        self.enable()

    def judge(self, prompt, output, model, **options):
        self.assertTrue(options['text_only'])
        self.assertFalse(options['retry_transient'])
        self.assertNotIn('skill', options)
        self.assertEqual(options['mode'], 'judge')
        self.assertEqual(model, self.automation['harnesses'][options['harness']]['model'])
        data = json.loads(prompt.splitlines()[-1])
        self.assertEqual(set(data) - {'measurement_in_answer'}, {'request', 'answer', 'skill', 'instructions', 'events'})
        self.assertNotIn(str(self.project), prompt)
        output.mkdir()
        correct = data['answer'] == 'Approved 8, Pending 7.'
        self.assertNotIn('previous', data)
        write_json(output / 'response.txt', {
            'task_outcome': 'success' if correct else 'failure',
            'instruction_effect': 'helped' if correct else 'neutral', 'applied': True,
            'requirement': data['request'], 'result': data['answer'],
            'instruction': 'Label the two counts Approved and Pending.',
            'check': 'Compare the labelled counts with 8 and 7.', 'avoidable_work': 'none',
            'possible_error': 'unknown', 'improvement': 'none',
            'alternative': 'The labels could also come from the request.',
            'references': ['request', 'answer', 'instructions', *(e['id'] for e in data['events'])]})
        write_json(output / 'usage.json', {'executor': {'total_tokens': 123, 'cost': 0.02}})
        return {'status': 'completed'}

    def pending(self, **kw):
        from scripts.learning_benefit_judge import run_pending

        config = kw.pop('config', self.config)
        with learning.connection(config) as db:
            kw.setdefault('reload_config', lambda: learning.config_for(self.project))
            return run_pending(config, db, **kw)

    def test_judge_is_off_by_default_reuses_decisions_and_never_grants_comparison(self):
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            self.turn('first')
            self.assertEqual(self.pending(), {'status': 'disabled'})
            model.assert_not_called()
            self.opt_in()
            self.turn('second', answer='Approved 16, Pending 7.')
            self.assertEqual(self.pending()['results'], {'judged': 2})
            first = self.summary()
            version, = first['versions']
            self.assertEqual((version['applied_tasks'], version['first_pass'], version['failures']), (2, 1, 1))
            self.assertEqual(first['judge']['tokens']['total'], 246)
            self.assertAlmostEqual(first['judge']['cost_usd']['total'], 0.04)
            self.assertEqual(first['controlled_comparison'], 'not_measured')
            self.assertEqual(self.pending()['results'], {})
            self.assertEqual(model.call_count, 2)
            self.assertEqual(self.cli('status')['current_assessment']['judge'], first['judge'])
            self.assertEqual(model.call_count, 2)
            self.assertFalse(self.config['automation']['ab_before_apply'])
            self.assertFalse(self.config['automation']['auto_apply'])

    @staticmethod
    def measurement(value, tool_id='query'):
        return {'tool': 'mcp__metrics__query', 'id': tool_id, 'completed': True, 'status': 'ok',
                'result_sample': json.dumps({'value': value, 'period': 'hour', 'unit': 'count',
                                              'other': 'raw output must stay local'})}

    def test_tool_measurement_is_a_local_literal_check_not_an_extra_number(self):
        from scripts import learning_benefit_judge as judge

        self.opt_in()
        for i, value in enumerate((8, 16, -8, 8.5)):
            self.turn(str(i), events=[self.measurement(value)])
        self.turn('ambiguous', events=[self.measurement(8), self.measurement(42, 'other')])
        self.turn('part', events=[self.measurement(8)], answer='Approved 18, Pending 8.7.')
        self.turn('no_call', events=[dict(self.measurement(8), completed=False)])
        with learning.connection(self.config) as db:
            inputs = [item['prompt'].rsplit('\n', 1) for item in judge._items(self.config, db)]
        data = [json.loads(payload) for _, payload in inputs]
        for (rubric, _), row in zip(inputs, data):
            self.assertEqual('measurement_in_answer' in rubric, 'measurement_in_answer' in row)
        self.assertEqual([x.get('measurement_in_answer') for x in data],
                         [True, False, False, False, None, False, None])
        self.assertEqual({**data[0], 'measurement_in_answer': False}, data[1])
        self.assertNotIn('raw output', json.dumps(data))
        self.assertNotIn('"value"', json.dumps(data))

    def test_measurement_never_matches_the_prefix_of_a_numeric_literal(self):
        from scripts.learning_benefit_evidence import measurement_in_answer

        self.turn('test', events=[self.measurement(8)])
        with learning.connection(self.config) as db:
            for text in ('8.5ms', '8,5ms', '8.5', '−8', '-8', '18', '8e3', '0.8', 'count8', '8x',
                         '−1,8', 'log1,8', '-1,8', 'item=1.2,8', '1,234,8', '8.e3', '8.E+03'):
                with self.subTest(text=text):
                    self.assertIs(measurement_in_answer(db, ('codex', 'session', 'test'), text), False)
            for text in ('Count 8.', '8, 7', '8%', 'count=8'):
                with self.subTest(text=text):
                    self.assertIs(measurement_in_answer(db, ('codex', 'session', 'test'), text), True)

    def test_repeated_native_id_does_not_invent_an_observed_correction(self):
        from scripts import learning_journal

        for turn in ('start', 'finish'):
            key = self.project, 'codex', 'session', turn
            learning.observe(*key, 'user', 'Report totals.', [])
            learning.observe(*key, 'assistant', 'Approved 8.', self.inventory[:1],
                             capture_facts={'journal': {'task_id': 'same', 'client': 'codex_cli'}})
        with learning.connection(self.config) as db:
            attempt, = db.execute('SELECT id FROM outcome_attempts WHERE ordinal=2').fetchone()
            learning_journal._event(db, attempt, learning_journal._digest('checked'),
                                    'verdict', 'artifact', 'success', artifact='a' * 64)
        row, = self.summary()['versions']
        self.assertEqual(row['observed_outcomes']['success'], 1)
        self.assertEqual(row['observed_outcomes']['corrected'], 0)

    def checked_turn(self, session, value, *, case='count', client='codex_cli', normalized=None,
                     kind='success', turn='result', task=None):
        from scripts import learning_journal as journal, learning_observations

        answer = 'Approved 16, Pending 7.' if kind == 'failure' else 'Approved 8, Pending 7.'
        self.turn(turn, session=session, client=client, answer=answer, usage={'input_tokens': 10, 'output_tokens': 3},
                  task=task)
        key = ('codex', session, turn)
        with learning.connection(self.config) as db:
            attempt = journal._keys(db, self.config, key)[1]
            bindings = json.loads(db.execute(
                "SELECT bindings FROM messages WHERE harness=? AND session=? AND turn=? AND role='assistant'",
                key).fetchone()[0])
            event = journal._digest(*key)
            if normalized:
                facts = {'family': case, 'input': journal._digest(value),
                         'normalized_body': journal._digest(normalized), 'checks': ['totals']}
                receipt = {'writer': event, 'events': [event], 'result': facts, 'bindings': bindings,
                           'tools': ['write']}
                db.execute("INSERT INTO task_checks VALUES(?,?,?,?,?,'verified',?)",
                           (*key, self.config['fingerprint'], '{}', json.dumps(receipt)))
                journal._event(db, attempt, event, 'verdict', 'task_check', 'success')
            else:
                proof = {'provenance': 'native', 'case_id': case, 'input_hash': journal._digest(value),
                         'skill': 'ledger', 'version': bindings['ledger'], 'tool_event_hashes': [event],
                         'artifacts': {'result': journal._digest('totals')}}
                learning_observations.write_observation(
                    db, *key, event, kind, 'account', value, bindings=bindings, case_id=case,
                    details={'proof': proof})
                observation = db.execute('SELECT last_insert_rowid()').fetchone()[0]
                journal._event(db, attempt, event, 'verdict', 'artifact', kind, observation_id=observation)

    def test_repair_needs_its_own_application(self):
        self.opt_in()
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            self.checked_turn('bad', 'alpha', kind='failure')
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.checked_turn('repair', 'alpha', kind='correction')
            before, = self.summary()['versions']
            self.assertEqual((before['measured_tasks'], before['corrections']), (0, 0))
            self.assertEqual(self.pending()['results'], {'judged': 1})
            after, = self.summary()['versions']
            self.assertEqual((after['measured_tasks'], after['corrections'], after['first_pass']), (1, 1, 0))
            self.assertEqual(model.call_count, 2)

    def test_checked_replays_keep_usage_but_do_not_inflate_evidence(self):
        self.opt_in()
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            for index, value in enumerate(('alpha', 'alpha', 'beta')):
                self.checked_turn(str(index), value)
            self.checked_turn('other-case', 'alpha', case='balance')
            self.checked_turn('desktop', 'alpha', client='codex_desktop')
            self.assertEqual(self.pending()['results'], {'judged': 5})
            first, desktop = self.summary()['versions']
            self.assertEqual((first['loaded_tasks'], first['applied_tasks'], first['measured_tasks']), (3, 3, 3))
            self.assertEqual((first['first_pass'], first['first_pass_rate']['denominator']), (3, 3))
            self.assertEqual(first['resources']['tokens']['total'], 52)
            self.assertEqual(len(first['recent']), 4)
            self.assertEqual(desktop['first_pass'], 1)
            self.assertEqual(self.pending()['results'], {})
            self.assertEqual(model.call_count, 5)

    def test_normalized_check_replay_and_late_negative_feedback(self):
        from scripts import learning_journal as journal

        self.opt_in()
        for session, value, normalized in [('one', 'alpha', 'x'), ('two', 'beta', 'y'), ('three', 'beta', 'x')]:
            self.checked_turn(session, value, normalized=normalized)
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge):
            self.assertEqual(self.pending()['results'], {'judged': 3})
        before, = self.summary()['versions']
        self.assertEqual((before['first_pass'], before['measured_tasks']), (1, 1))
        with learning.connection(self.config) as db:
            attempt = journal._keys(db, self.config, ('codex', 'one', 'result'))[1]
            journal._event(db, attempt, journal._digest('late'), 'verdict', 'feedback', 'failure')
        after, = self.summary()['versions']
        self.assertEqual((after['loaded_tasks'], after['first_pass']), (1, 0))
        self.assertNotEqual(before['data_version'], after['data_version'])
        self.assertNotEqual(after['follow_up'], 'keep')
        self.assertEqual(after['resources'], before['resources'])

    def test_literal_aliases_across_attempts_of_one_task(self):
        self.checked_turn('one', 'alpha', normalized='first', task='copy')
        self.checked_turn('one', 'alpha', normalized='second', task='copy', turn='again')
        self.checked_turn('two', 'alpha', normalized='third')
        row, = self.summary()['versions']
        self.assertEqual(row['loaded_tasks'], 1)
        self.assertEqual(len(row['recent']), 2)
        self.assertEqual(row['resources']['tokens']['total'], 39)

    def test_mixed_inputs_are_not_an_additional_measurement(self):
        self.opt_in()
        for value in ('alpha', 'beta'):
            self.checked_turn('mixed', value, turn=value, task='both')
            self.checked_turn(value, value)
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge):
            self.pending()
        row, = self.summary()['versions']
        self.assertEqual((row['first_pass'], row['measured_tasks'], row['ambiguous_tasks']), (2, 2, 1))
        self.assertEqual(row['resources']['tokens']['total'], 52)

    def test_linked_retry_does_not_transfer_an_earlier_application(self):
        self.opt_in()
        self.checked_turn('one', 'alpha', kind='failure')
        self.checked_turn('two', 'alpha', kind='failure', task='copy')
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge):
            self.pending()
        self.checked_turn('two', 'alpha', kind='correction', task='copy', turn='again')
        row, = self.summary()['versions']
        self.assertEqual((row['applied_tasks'], row['measured_tasks'], row['corrections']), (1, 0, 0))
        self.assertEqual(row['resources']['tokens']['total'], 39)

    def test_mirror_requires_the_same_cited_events_in_both_journals(self):
        from scripts import learning_profile

        self.opt_in(harnesses=['hermes'])
        profile = self.home / 'hermes-profile'
        profile.mkdir()
        self.cli('enable', profile, '--auto-import')
        event = {'id': 'read', 'tool': 'read', 'completed': True, 'status': 'ok'}
        self.turn('one', client='hermes', profile=profile, events=[event])
        scope = learning_profile.profile_context(self.project, profile)

        def fresh():
            return learning_profile.profile_policy(scope)

        def copy_count():
            learning.import_hermes(self.project, profile, completed_session='session', automatic=True)
            with learning.connection(self.config) as db:
                return db.execute("SELECT COUNT(*) FROM benefit_jobs WHERE status='mirror'").fetchone()[0]

        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            self.assertEqual(self.pending(config=fresh(), reload_config=fresh)['results'], {'judged': 1})
            self.assertEqual(copy_count(), 1)
            with learning.connection(fresh()) as db:
                raw, = db.execute('SELECT decision FROM benefit_jobs').fetchone()
                wrong = dict(json.loads(raw), event_ids=['a' * 64])
                db.execute('UPDATE benefit_jobs SET decision=?', (json.dumps(wrong),))
            self.assertEqual(copy_count(), 0)
            with learning.connection(fresh()) as db:
                db.execute('UPDATE benefit_jobs SET decision=?', (raw,))
            self.assertEqual(copy_count(), 1)
            with learning.connection(fresh()) as db:
                db.execute("UPDATE outcome_reads SET basis='unconfirmed'")
            self.assertEqual(copy_count(), 0)
            with learning.connection(fresh()) as db:
                db.execute("UPDATE outcome_reads SET basis='bound'")
            self.assertEqual(copy_count(), 1)
            with learning.connection(fresh()) as db:
                db.execute("DELETE FROM outcome_events WHERE kind='action'")
            self.assertEqual(copy_count(), 0)
            model.assert_called_once()

    def test_measurement_receipt_expires_without_a_new_charge(self):
        self.opt_in()
        self.turn('query', events=[self.measurement(8)])
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.assertEqual(self.summary()['versions'][0]['first_pass'], 1)
            with learning.connection(self.config) as db:
                db.execute("DELETE FROM observations WHERE kind='turn_facts'")
            self.assertEqual(self.summary()['versions'][0]['measured_tasks'], 0)
            self.assertEqual(self.pending()['results'], {})
            model.assert_called_once()
        self.assertEqual(self.summary()['judge']['calls_24h'], 1)

    def test_judgment_preserves_only_categorical_diagnostics_bound_to_the_step(self):
        from scripts import learning_benefit_judge as judge

        self.opt_in()
        self.turn('one', events=[{'id': 'read', 'tool': 'read', 'completed': True, 'status': 'ok'}])

        def revision(prompt, output, model, **options):
            run = self.judge(prompt, output, model, **options)
            path = output / 'response.txt'
            payload = json.loads(path.read_text())
            payload.update(possible_error='prevented', avoidable_work='unnecessary_action',
                           improvement='remove_repetition', check='The labels avoided a swap. Private analysis.')
            write_json(path, payload)
            return run

        with patch.object(judge, 'run_model', side_effect=revision) as model:
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.assertEqual(self.pending()['results'], {})
            model.assert_called_once()
        row, = self.summary()['versions']
        task, = row['recent']
        check, = task['independent_checks']
        self.assertEqual(check['instruction_id'], task['instruction_ids'][0])
        self.assertEqual(check['diagnosis'], {'possible_error': 'prevented', 'avoidable_work': 'unnecessary_action',
                                             'improvement': 'remove_repetition'})
        self.assertEqual(len(check['event_ids']), 1)
        self.assertIn(check['event_ids'][0], task['event_ids'])
        self.assertEqual((task['observed_outcome'], task['task_outcome']), ('unknown', 'success'))
        self.assertIsNone(task['problem'])
        with learning.connection(self.config) as db:
            raw, = db.execute('SELECT decision FROM benefit_jobs').fetchone()
        for needle in ('Private analysis', 'Approved', 'could also come'):
            self.assertNotIn(needle, raw + json.dumps(row))

    def test_diagnostics_need_a_consistent_effect_and_cited_action(self):
        from scripts import learning_benefit_judge as judge

        self.opt_in()
        self.turn('case')
        with learning.connection(self.config) as db:
            item, = judge._items(self.config, db)
        data = item['data']
        answer = dict(task_outcome='failure', applied=True, instruction_effect='harmed',
                      requirement=data['request'], result=data['answer'],
                      instruction='Label the two counts Approved and Pending.', check='Check missing input.',
                      alternative='The source could be incomplete.', references=['request', 'answer', 'instructions'],
                      avoidable_work='unknown', possible_error='caused', improvement='add_check')
        self.assertEqual(judge._verify(item, answer)['diagnosis']['possible_error'], 'caused')
        for change in ({'possible_error': 'prevented'}, {'task_outcome': 'success'},
                       {'improvement': 'free text'}, {'avoidable_work': 'unnecessary_action'},
                       {'applied': False, 'instruction': '', 'instruction_effect': 'unknown',
                        'possible_error': 'unknown', 'references': ['request', 'answer']}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                judge._verify(item, {**answer, **change})

    def test_conflict_does_not_convert_a_direct_success_into_an_observed_failure(self):
        from scripts import learning_assessment, learning_journal

        self.turn('direct')
        with learning.connection(self.config) as db:
            attempt, = db.execute('SELECT id FROM outcome_attempts').fetchone()
            learning_journal._event(db, attempt, learning_journal._digest('checked'),
                                    'verdict', 'artifact', 'success', artifact='a' * 64)
            group, = learning_assessment.attempts(db, self.config)
        receipt, = group[0]['reads']
        checks = {(attempt, *receipt): [dict(id='judge', method='judge', task_outcome='failure',
                                             applied=True, instruction_effect='harmed')]}
        task = learning_assessment._task(group, receipt, 'codex_cli', checks)
        self.assertEqual((task['observed_outcome'], task['task_outcome'], task['instruction_effect']),
                         ('success', 'unknown', 'unknown'))
        self.assertTrue(task['conflict'])
        self.assertIsNone(task['problem'])
        self.assertEqual(task['independent_checks'][0]['task_outcome'], 'failure')

    def test_old_judge_receipt_needs_neither_new_data_nor_a_second_charge(self):
        self.opt_in()
        self.turn('first')
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            self.assertEqual(self.pending()['results'], {'judged': 1})
            with learning.connection(self.config) as db:
                decision = json.loads(db.execute('SELECT decision FROM benefit_jobs').fetchone()[0])
                for key in ('diagnosis', 'event_ids'):
                    decision.pop(key, None)
                db.execute('UPDATE benefit_jobs SET decision=?', (json.dumps(decision),))
            self.assertEqual(self.pending()['results'], {})
            model.assert_called_once()
        row, = self.summary()['versions']
        self.assertEqual(row['first_pass'], 1)
        self.assertNotIn('diagnosis', row['recent'][0]['independent_checks'][0])

    def test_judge_without_observable_result_abstains_once(self):
        self.opt_in()
        self.turn('missing')

        def abstain(prompt, output, model, **options):
            result = self.judge(prompt, output, model, **options)
            path = output / 'response.txt'
            write_json(path, dict(json.loads(path.read_text()), applied=False, instruction='', references=[],
                                  task_outcome='unknown', instruction_effect='unknown', improvement='unknown'))
            return result

        with patch('scripts.learning_benefit_judge.run_model', side_effect=abstain) as model:
            self.assertEqual(self.pending()['results'], {'abstained': 1})
            self.assertEqual(self.pending()['results'], {})
            model.assert_called_once()
        result = self.summary()
        self.assertEqual(result['judge']['tokens']['total'], 123)
        self.assertEqual(result['versions'][0]['measured_tasks'], 0)

    def test_explicit_bounds_and_two_budgets_survive_restarts_and_config_changes(self):
        from scripts.learning_automation import parse_automation

        for setting in (False, {'enabled': True}, {'enabled': 1}, {'max_calls_24h': 1.5},
                        {'enabled': True, 'max_calls_24h': True, 'max_input_bytes_24h': 1},
                        {'enabled': True, 'max_calls_24h': 1, 'max_input_bytes_24h': 0}):
            with self.assertRaises(ValueError):
                parse_automation({'automation': {'benefit_judge': setting}})
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            self.opt_in(size=5)
            self.turn('one')
            self.turn('two')
            self.assertEqual(self.pending()['results'], {'over_input_limit': 2})
            model.assert_not_called()
            self.opt_in(calls=1)
            self.assertEqual(self.pending()['results'], {'judged': 1, 'budget_exhausted': 1})
            self.assertEqual(self.pending()['results'], {'budget_exhausted': 1})
            self.assertEqual(model.call_count, 1)
            with learning.connection(self.config) as db:
                db.execute("DELETE FROM messages WHERE turn='one'")
            self.assertEqual(self.summary()['versions'][0]['measured_tasks'], 0)
            self.assertEqual(self.pending()['results'], {'budget_exhausted': 1})
            self.opt_in(calls=2)
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.assertEqual(model.call_count, 2)
            self.assertEqual(self.summary()['judge']['calls_24h'], 2)

    def test_timeout_retry_is_bounded_and_invalid_proof_is_not_replayed(self):
        self.opt_in(calls=5)
        self.turn('first')
        with patch('scripts.learning_benefit_judge.run_model', return_value={'status': 'timeout'}) as model:
            self.assertEqual(self.pending()['results'], {'timeout': 1})
            model.assert_called_once()

        def invalid(prompt, output, model, **kw):
            run = self.judge(prompt, output, model, **kw)
            answer = json.loads((output / 'response.txt').read_text())
            answer['references'].append('not-a-fact')
            write_json(output / 'response.txt', answer)
            return run

        with patch('scripts.learning_benefit_judge.run_model', side_effect=invalid) as model:
            self.assertEqual(self.pending()['results'], {'invalid': 1})
            self.assertEqual(self.pending()['results'], {})
            model.assert_called_once()
        result = self.summary()
        self.assertEqual(result['versions'][0]['task_outcomes']['success'], 0)
        self.assertEqual(result['judge']['calls_24h'], 2)
        self.assertIsNone(result['judge']['tokens']['total'])

    def test_changed_consent_or_evidence_before_and_after_admission(self):
        self.opt_in()
        self.turn('first')
        denied = {**self.config, 'learning_permissions': {'background': False}}
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.fail):
            self.assertEqual(self.pending(config=denied)['status'], 'disabled')
            self.assertEqual(self.pending(reload_config=lambda: None)['status'], 'unavailable')
            reloads = iter([self.config, denied])
            self.assertEqual(self.pending(reload_config=lambda: next(reloads))['results'], {'withdrawn': 1})
            self.assertEqual(self.summary()['judge']['calls_24h'], 0)
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge):
            current = self.config

            def withdraw(*args, **kwargs):
                nonlocal current
                current = denied
                return self.judge(*args, **kwargs)

            with patch('scripts.learning_benefit_judge.run_model', side_effect=withdraw):
                self.assertEqual(self.pending(reload_config=lambda: current)['results'], {'discarded': 1})
            self.assertEqual(self.summary()['judge']['calls_24h'], 1)
            self.assertEqual(self.summary()['versions'][0]['applied_tasks'], 0)
            self.assertEqual(self.pending()['results'], {})
            self.turn('another')
            self.install('ledger', 'Require different counts.')
            self.assertEqual(self.pending()['results'], {})

    def test_per_task_step_must_belong_to_only_one_skill_and_be_supported(self):
        self.opt_in()
        self.turn('both', count=2)
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge):
            self.assertEqual(self.pending()['results'], {'invalid': 2})
            for row in self.summary()['versions']:
                self.assertEqual(row['measured_tasks'], 0)
            self.assertEqual(self.pending()['results'], {})

    def test_negative_feedback_overrides_even_a_positive_judge_without_rebilling(self):
        self.opt_in()
        self.turn('first')
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.assertEqual(self.summary()['versions'][0]['first_pass'], 1)
            self.turn('correction', prompt='Fix the second count.', target='first', count=0)
            self.assertEqual(self.pending()['results'], {})
            row, = self.summary()['versions']
            self.assertEqual((row['first_pass'], row['applied_tasks']), (0, 1))
            self.assertEqual(row['instruction_effects']['helped'], 0)
            self.assertEqual(row['conflicts'], 1)
            model.assert_called_once()

    def test_scheduled_pass_runs_without_a_draft_but_manual_and_early_passes_do_not_judge(self):
        from scripts import learning_dispatch, learning_worker

        self.opt_in()
        self.turn('first')
        with (patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model,
              patch('scripts.learning_worker.run_model', side_effect=self.fail),
              patch('scripts.learning_history_repeated.run_model', side_effect=self.fail),
              patch('scripts.runtime.run_model', side_effect=self.fail),
              patch('scripts.learning_batch._plan', return_value=[])):
            with learning.private_worker_file(self.config['state'] / 'worker.lock') as lock:
                report = learning_worker.work(self.config, lock_fd=os.dup(lock.fileno()))
            self.assertEqual(report['trigger']['kind'], 'scheduled')
            self.assertEqual(report['benefit_judge']['results'], {'judged': 1})
            self.turn('later')
            for trigger in ('manual', 'after_turn', 'catchup'):
                early = {'status': 'done', 'trigger': {'kind': trigger}}
                with (learning.connection(self.config) as db,
                      learning_dispatch.automatic(self.config, db, background=True)):
                    learning_worker._assess_due(self.config, db, early, self.fail)
                self.assertNotIn('benefit_judge', early)
            model.assert_called_once()

    def test_four_client_routes_profile_import_and_no_duplicate_review(self):
        from scripts import learning_profile

        self.opt_in(harnesses=['codex', 'opencode', 'hermes'])
        profile = self.home / 'hermes-profile'
        profile.mkdir()
        self.cli('enable', profile, '--auto-import')
        for client in ('codex_cli', 'codex_desktop', 'opencode'):
            self.turn(client, client=client, events=[self.measurement(8)])
        self.turn('hermes', client='hermes', profile=profile, events=[self.measurement(8)])
        scope = learning_profile.profile_context(self.project, profile)

        def fresh():
            return learning_profile.profile_policy(scope)

        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            self.assertEqual(self.pending()['results'], {'judged': 3})
            self.assertIsNotNone(fresh())
            self.assertEqual(self.pending(config=fresh(), reload_config=fresh)['results'], {'judged': 1})
            for _ in range(2):
                learning.import_hermes(self.project, profile, completed_session='session', automatic=True)
                self.assertEqual(self.pending()['results'], {})
            model_harnesses = [call.kwargs['harness'] for call in model.call_args_list]
            self.assertCountEqual(model_harnesses, ['codex', 'codex', 'opencode', 'hermes'])
            direct = self.cli('status', profile)['current_assessment']
            shared = self.cli('status')['current_assessment']
            self.assertEqual((shared['judge']['calls_24h'], direct['judge']['calls_24h']), (3, 1))
            self.assertEqual(len(shared['versions']), 4)
            self.assertEqual([r['first_pass'] for r in shared['versions']], [1] * 4)
            source, = direct['versions']
            mirror, = [r for r in shared['versions'] if r['client'] == 'hermes']
            self.assertEqual(source['recent'][0]['data_version'], mirror['recent'][0]['data_version'])
            for entry in shared['versions']:
                check, = entry['recent'][0]['independent_checks']
                self.assertEqual(check['diagnosis']['possible_error'], 'unknown')
                self.assertEqual(len(check['event_ids']), 1)
            self.assertNotIn('Approved', json.dumps(shared))
            original = learning.config_for

            def paused(*args, **kwargs):
                config = original(*args, **kwargs)
                return {**config, 'continuous_disabled': True} if kwargs.get('hermes_home') else config

            with patch.object(learning, 'config_for', side_effect=paused):
                learning.import_hermes(self.project, profile)
            self.assertEqual(len([v for v in self.summary()['versions']
                                  if v['client'] == 'hermes' and v['measured_tasks'] == 1]), 1)
            with learning.connection(self.config) as db:
                db.execute("DELETE FROM benefit_jobs WHERE status='mirror'")
            with patch.object(learning, 'config_for', side_effect=paused):
                learning.import_hermes(self.project, profile)
            with learning.connection(self.config) as db:
                self.assertIsNone(db.execute("SELECT 1 FROM benefit_jobs WHERE status='mirror'").fetchone())
            learning.import_hermes(self.project, profile)
            self.assertEqual(len([v for v in self.summary()['versions']
                                  if v['client'] == 'hermes' and v['measured_tasks'] == 1]), 1)
            with learning.connection(fresh()) as db:
                db.execute("DELETE FROM observations WHERE kind='turn_facts'")
            with patch.object(learning, 'config_for', side_effect=paused):
                learning.import_hermes(self.project, profile)
            refreshed = [v for v in self.summary()['versions'] if v['client'] == 'hermes']
            self.assertEqual([v['measured_tasks'] for v in refreshed], [0])
            self.assertEqual(model.call_count, 4)
            with learning.connection(fresh()) as db:
                db.execute("DELETE FROM messages WHERE role='assistant'")
            learning.import_hermes(self.project, profile)
            self.assertEqual(len(self.summary()['versions']), 3)

    def republication(self, *, timed=True):
        hashes, receipts = [], []
        for i, (content, cost) in enumerate(zip('ABCB', (200, 30, 50, 110))):
            source = str(self.install('ledger', content))
            self.inventory = sorted(learning.source_inventory(self.config), key=lambda x: x['path'])
            version = self.inventory[0]['snapshot_hash']
            hashes.append(version)
            if i:
                key = f'publish-{i}'
                path = self.config['state'] / 'candidates' / key / 'candidate.json'
                path.parent.mkdir(parents=True)
                pair = {'before_hash': hashes[-2], 'after_hash': version}
                record = {
                    'id': key, 'name': 'ledger', 'kind': 'revision', 'created_at': 10 - i,
                    'status': 'applied_checked', 'source_path': source, 'target_path': source,
                    'source_hash': hashes[-2], 'candidate_hash': version,
                    'catalog': {'verified': True, 'target_hash': version},
                    'publication': dict(pair, event_id=f'{key}:{version}', name='ledger',
                                        active=True, created_at=i, confirmed_at=i + .05),
                    'promotion': dict(pair, timestamp=i, source=source),
                }
                write_json(path, record)
                receipts.append(path)
            stamp = {'started_at_ms': i * 1000 + 100, 'finished_at_ms': i * 1000 + 500} if timed else {}
            self.turn(str(i), session=f'visit-{i}', usage={'input_tokens': cost, 'output_tokens': 0},
                      timing=stamp)
        self.assertEqual(hashes[1], hashes[3])
        return hashes, receipts

    def test_returning_hash_uses_only_adjacent_publication_periods(self):
        (a, b, c, _), paths = self.republication()
        original = [p.read_bytes() for p in paths]
        report = self.cli('status')
        result = report['current_assessment']
        latest = {row['version']: row for row in result['comparisons']}
        self.assertEqual(set(latest), {b, c})
        self.assertEqual(latest[b]['previous_version'], c)
        self.assertEqual(latest[b]['observed_change_per_loaded_task']['tokens'], 60)
        self.assertEqual(latest[c]['observed_change_per_loaded_task']['tokens'], 20)
        self.assertEqual(latest[b]['candidate_id'], 'publish-3')
        self.assertEqual(latest[b]['current']['loaded_tasks'], 1)
        self.assertIsNone(latest[b]['controlled_delta'])
        self.assertEqual(result['comparison_gaps'], [])
        self.assertEqual({row['version']: row['resources']['tokens']['total'] for row in result['versions']},
                         {a: 200, b: 140, c: 50})
        self.assertEqual([p.read_bytes() for p in paths], original)
        self.assertNotIn('publication_ms', json.dumps(report['candidates']))
        records = learning.staged_candidates(self.config['state'], limit=None, assessment=self.config)
        with learning.connection(self.config) as db:
            unrelated = dict(records[-1], source_id='f' * 64, status='rolled_back')
            draft = dict(records[0], status='staged', id='draft')
            draft.pop('publication_ms')
            for order in (records, list(reversed(records)), [*records, unrelated, draft], [*records, records[0]]):
                check = learning_outcomes.current_assessment(db, self.config, candidates=order)
                self.assertEqual(check['comparisons'], result['comparisons'])
                self.assertEqual(check['comparison_gaps'], [])

    def test_missing_period_or_incomplete_lineage_is_not_an_estimate(self):
        self.republication(timed=False)
        result = self.cli('status')['current_assessment']
        self.assertEqual(result['comparisons'], [])
        self.assertEqual({g['reason'] for g in result['comparison_gaps']}, {'unbound_period'})
        self.assertEqual(len(result['versions']), 3)

    def test_confirmed_periods_can_resume_after_legacy_publication(self):
        (_, b, c, _), paths = self.republication()
        first = json.loads(paths[0].read_text())
        del first['publication']['confirmed_at']
        write_json(paths[0], first)
        current = self.cli('status')['current_assessment']
        pair, = current['comparisons']
        self.assertEqual((pair['version'], pair['previous_version']), (b, c))
        self.assertEqual(pair['observed_change_per_loaded_task']['tokens'], 60)

    def test_unordered_changed_or_reverted_publications_do_not_guess_a_period(self):
        _, paths = self.republication()
        original = json.loads(paths[-1].read_text())
        for problem in ('missing', 'tied', 'rolled_back', 'manual_change', 'wrong_target', 'unconfirmed',
                        'wrong_event', 'different_stamp', 'applying', 'source_hash', 'candidate_hash', 'status',
                        'unfinished_clock', 'older_receipt'):
            with self.subTest(problem=problem):
                changed = json.loads(json.dumps(original))
                if problem == 'missing':
                    del changed['publication']
                elif problem == 'tied':
                    changed['publication']['created_at'] = changed['promotion']['timestamp'] = 2
                elif problem == 'rolled_back':
                    changed['status'] = 'rolled_back'
                    changed['publication']['active'] = False
                elif problem == 'manual_change':
                    changed['source_hash'] = changed['publication']['before_hash'] = 'a' * 64
                    changed['promotion']['before_hash'] = changed['source_hash']
                elif problem == 'wrong_target':
                    changed['target_path'] += '-other'
                elif problem == 'wrong_event':
                    changed['publication']['event_id'] = 'another'
                elif problem == 'different_stamp':
                    changed['publication']['created_at'] = 7
                elif problem == 'applying':
                    changed['status'] = 'applying'
                    del changed['publication']
                elif problem == 'unfinished_clock':
                    changed['publication']['confirmed_at'] = 1
                elif problem == 'older_receipt':
                    del changed['publication']['confirmed_at']
                elif problem in ('source_hash', 'candidate_hash', 'status'):
                    del changed[problem]
                else:
                    changed['catalog']['verified'] = False
                write_json(paths[-1], changed)
                current = self.cli('status')['current_assessment']
                self.assertEqual(current['comparisons'], [])
                self.assertEqual({g['reason'] for g in current['comparison_gaps']}, {'unconfirmed_lineage'})

    def test_task_crossing_publication_cannot_enter_either_period(self):
        (_, b, c, _), _paths = self.republication()
        with learning.connection(self.config) as db:
            db.execute('UPDATE outcome_attempts SET started_at_ms=3020 WHERE started_at_ms=3100')
        current = self.cli('status')['current_assessment']
        self.assertEqual([pair['version'] for pair in current['comparisons']], [c])
        self.assertEqual([gap['version'] for gap in current['comparison_gaps']], [b])
        self.assertEqual(current['comparison_gaps'][0]['reason'], 'unbound_period')

    def test_middle_period_also_needs_a_complete_interval(self):
        self.republication()
        with learning.connection(self.config) as db:
            db.execute('UPDATE outcome_attempts SET finished_at_ms=NULL WHERE started_at_ms=2100')
        current = self.cli('status')['current_assessment']
        self.assertEqual(current['comparisons'], [])
        self.assertEqual(len(current['comparison_gaps']), 2)

    def test_same_task_on_two_snapshots_keeps_cost_outside_adjacent_pairs(self):
        (_, b, c, _), _paths = self.republication()
        with learning.connection(self.config) as db:
            db.execute('''UPDATE outcome_attempts SET ordinal=2,
                          task=(SELECT task FROM outcome_attempts WHERE started_at_ms=2100)
                          WHERE started_at_ms=3100''')
        current = self.cli('status')['current_assessment']
        self.assertEqual(current['comparisons'], [])
        self.assertEqual({gap['version'] for gap in current['comparison_gaps']}, {b, c})
        self.assertEqual(sum(v['resources']['tokens']['total'] for v in current['versions']), 390)

    def test_missing_predecessor_cannot_reuse_an_older_period(self):
        (_, b, c, _), _paths = self.republication()
        with learning.connection(self.config) as db:
            db.execute("UPDATE outcome_attempts SET state='unpaired' WHERE started_at_ms=2100")
        current = self.cli('status')['current_assessment']
        self.assertEqual(current['comparisons'], [])
        self.assertEqual({(g['version'], g['reason']) for g in current['comparison_gaps']},
                         {(b, 'unbound_period'), (c, 'unbound_period')})

    def test_waiting_for_first_use_has_a_gap_for_the_new_version(self):
        (_, b, _, _), paths = self.republication()
        with learning.connection(self.config) as db:
            db.execute("UPDATE outcome_attempts SET state='unpaired' WHERE started_at_ms>1000")
            records = learning.staged_candidates(self.config['state'], limit=None, assessment=self.config)
            one = [r for r in records if r['id'] == paths[0].parent.name]
            report = learning_outcomes.current_assessment(db, self.config, candidates=one)
        self.assertEqual(report['comparisons'], [])
        gap, = report['comparison_gaps']
        self.assertEqual((gap['version'], gap['reason']), (b, 'unbound_period'))

    def test_hash_rotation_matches_only_shared_families_and_preserves_publication(self):
        self.opt_in()
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            self.turn('one', usage={'input_tokens': 100, 'output_tokens': 25})
            self.turn('unrelated', prompt='Make a label for this stationery item.')
            self.assertEqual(self.pending()['results'], {'judged': 2})
            previous, = self.summary()['versions']
            root = self.install('ledger', 'Use whole numbers.')
            self.inventory = learning.source_inventory(self.config)
            self.inventory.sort(key=lambda i: i['path'])
            current = self.inventory[0]['snapshot_hash']
            self.assertNotEqual(current, previous['version'])
            publication = {'id': 'example', 'name': 'ledger', 'kind': 'revision',
                           'candidate_hash': current, 'source_hash': previous['version'],
                           'source_path': str(root), 'status': 'applied_checked', 'created_at': 7,
                           'lesson': {'benefit': 'unmeasured'}}
            path = self.config['state'] / 'candidates' / 'example' / 'candidate.json'
            path.parent.mkdir(parents=True)
            write_json(path, publication)
            frozen = path.read_bytes()
            self.turn('another', usage={'input_tokens': 90, 'output_tokens': 10})
            self.assertEqual(self.pending()['results'], {'judged': 1})
            status = self.cli('status')
            self.assertEqual(path.read_bytes(), frozen)
            self.assertEqual(status['publications'][0]['lesson'], publication['lesson'])
            result = status['current_assessment']
            self.assertEqual(len(result['versions']), 2)
            old, = [v for v in result['versions'] if v['version'] == previous['version']]
            self.assertEqual(previous['data_version'], old['data_version'])
            match, = result['comparisons']
            self.assertEqual(match['matched_families'], 1)
            self.assertEqual([match[k]['loaded_tasks'] for k in ('previous', 'current')], [1, 1])
            self.assertEqual(match['observed_change_per_loaded_task']['tokens'], -25)
            self.assertIsNone(match['controlled_delta'])
            self.assertEqual(model.call_count, 3)

    def test_protected_task_or_instruction_is_not_a_judge_input(self):
        self.automation['cases'] = {'ledger': {'train': 'train.json', 'holdout': 'holdout.json'}}
        held = 'Sort the red and green counters for warehouse Omega.'
        for split, prompt in [('train', 'Show all yellow widgets in a table.'), ('holdout', held)]:
            write_json(self.project / f'{split}.json',
                       {'evals': [{'id': split, 'prompt': prompt, 'expectations': ['Include the count.'],
                                   'checks': [{'type': 'contains', 'value': 'Red and green.',
                                               'text': 'Both warehouse groups are present.'}]}]})
        self.opt_in()
        self.turn('protected', prompt=held)
        self.turn('quoted', answer='Report follows. ' + held)
        self.turn('expectation', answer='For the report, include the count.')
        self.turn('rubric', answer='Both warehouse groups are present.')
        self.turn('isolated-value', answer='Red and green.')
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.fail):
            self.assertEqual(self.pending()['results'], {})
        self.install('ledger', held)
        self.inventory = sorted(learning.source_inventory(self.config), key=lambda x: x['path'])
        self.turn('instruction')
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.fail):
            self.assertEqual(self.pending()['results'], {})
            self.assertEqual(self.summary()['judge']['calls_24h'], 0)

    def test_confirmed_unissued_preflight_is_not_a_model_call(self):
        from hashlib import sha256

        self.opt_in(calls=1)
        self.turn('one')

        def preflight(prompt, output, model, **options):
            output.mkdir()
            write_json(output / 'request.json', {'run_id': 'a' * 32, 'output': str(output), 'admission_required': False})
            write_json(output / 'timing.json', {'request': None})
            return {'status': 'preflight_error', 'run_id': 'a' * 32,
                    'evidence_hashes': {k: sha256((output / k).read_bytes()).hexdigest()
                                        for k in ('request.json', 'timing.json')}}

        with patch('scripts.learning_benefit_judge.run_model', side_effect=preflight):
            self.assertEqual(self.pending()['results'], {'deferred': 1})
            self.assertEqual(self.summary()['judge']['calls_24h'], 0)
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge):
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.assertEqual(self.summary()['judge']['calls_24h'], 1)

    def test_wait_before_launch_cannot_free_the_quota_early(self):
        self.opt_in(calls=1)
        self.turn('one')
        clock = [1_800_000_000]

        def delayed(*args, **kwargs):
            clock[0] += 3600
            return self.judge(*args, **kwargs)

        with (patch('scripts.learning_benefit_store.time.time', side_effect=lambda: clock[0]),
              patch('scripts.learning_benefit_judge.run_model', side_effect=delayed) as model):
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.turn('two')
            clock[0] += 23 * 3600 + 1
            self.assertEqual(self.pending()['results'], {'budget_exhausted': 1})
            model.assert_called_once()
            clock[0] += 3600
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.assertEqual(model.call_count, 2)

    def test_joint_delivery_requires_the_same_route_for_every_skill(self):
        self.policy['skills'] = {
            'summary': {'harnesses': {'codex': {'model': 'test-model', 'judge_model': 'other'}}}}
        self.opt_in()
        self.assertIn('judge_model', self.config['skills']['summary']['harnesses']['codex'])
        self.turn('joint', count=2)
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.fail):
            self.assertEqual(self.pending()['results'], {})
        self.assertEqual(self.summary()['judge']['calls_24h'], 0)

    def test_profile_with_ab_required_does_not_acquire_another_workflow(self):
        from scripts import learning_profile

        self.automation.update(ab_before_apply=True, permissions={'capture': True})
        self.opt_in(harnesses=['codex', 'hermes'])
        profile = self.home / 'hermes-profile'
        profile.mkdir()
        self.cli('enable', profile, '--auto-import')
        self.assertIsNone(learning_profile.profile_policy(learning_profile.profile_context(self.project, profile)))
        status = self.cli('status', profile)
        self.assertEqual(status['current_assessment']['judge']['unavailable'],
                         'hermes_profile_requires_ab_before_apply_false')

    def timed_read(self, turn, version, model):
        self.install('ledger', version)
        self.inventory = sorted(learning.source_inventory(self.config), key=lambda x: x['path'])
        facts = {'journal': {'client': 'codex_cli', 'timing': {'live': True, 'model': model},
                             'usage': {'cost_usd': 0.04}}}
        key = self.project, 'codex', turn, turn
        learning.observe(*key, 'user', 'Count the records.', [], capture_facts=facts)
        learning.observe(*key, 'assistant', 'Eight records.', self.inventory[:1], capture_facts=facts)
        return self.inventory[0]['snapshot_hash']

    def test_expiring_another_versions_model_does_not_change_this_estimate(self):
        def read():
            return {r['version']: r for r in self.summary()['versions']}

        a = self.timed_read('first', 'A', 'private-one')
        b = self.timed_read('second', 'B', 'private-two')
        original = read()
        self.assertNotEqual(original[a]['models'], original[b]['models'])
        with learning.connection(self.config) as db:
            db.execute("DELETE FROM request_timings WHERE rowid=(SELECT MIN(rowid) FROM request_timings)")
        after = read()
        self.assertEqual(after[a]['models'], {'unknown': 1})
        self.assertNotEqual(after[a]['data_version'], original[a]['data_version'])
        self.assertEqual(after[b]['resources'], original[b]['resources'])
        self.assertEqual(after[b]['recent'][0]['data_version'], original[b]['recent'][0]['data_version'])
        self.assertEqual(after[b]['data_version'], original[b]['data_version'])

    def test_model_order_is_irrelevant_but_swapping_models_between_attempts_is_not(self):
        self.timed_read('first', 'A', 'private-one')
        self.timed_read('second', 'A', 'private-two')
        original, = self.summary()['versions']
        self.assertEqual(sorted(original['models'].values()), [1, 1])
        with learning.connection(self.config) as db:
            a, b = db.execute('SELECT rowid, sample FROM request_timings ORDER BY rowid')
            db.execute('UPDATE request_timings SET rowid=? WHERE rowid=?', (b[0]+1, a[0]))
        reordered, = self.summary()['versions']
        self.assertEqual(reordered['data_version'], original['data_version'])
        with learning.connection(self.config) as db:
            db.execute('UPDATE request_timings SET sample=CASE WHEN rowid=? THEN ? ELSE ? END', (b[0], a[1], b[1]))
        swapped, = self.summary()['versions']
        self.assertEqual(swapped['models'], original['models'])
        self.assertNotEqual(swapped['data_version'], original['data_version'])

    def test_same_display_label_cannot_hide_a_changed_model_or_cost(self):
        from scripts import learning_timing_store as store

        self.timed_read('first', 'A', 'private-one')
        self.timed_read('second', 'A', 'private-one')
        original, = self.summary()['versions']
        self.assertEqual(list(original['models'].values()), [2])
        tag = store._tag('model', 'private-two')
        with learning.connection(self.config) as db:
            db.execute("UPDATE request_timings SET sample=json_set(sample,'$.model',?)", (tag,))
        changed, = self.summary()['versions']
        self.assertEqual(changed['models'], original['models'])
        self.assertNotIn(tag, json.dumps(changed))
        self.assertNotIn('private-two', json.dumps(changed))
        self.assertNotEqual(changed['data_version'], original['data_version'])
        with learning.connection(self.config) as db:
            db.execute("UPDATE request_timings SET sample=json_set(sample,'$.cost_usd',0.10)")
        updated, = self.summary()['versions']
        self.assertEqual(updated['resources']['cost_usd']['total'], 0.20)
        self.assertNotEqual(updated['data_version'], changed['data_version'])
        self.assertEqual(self.summary()['versions'][0]['data_version'], updated['data_version'])

    def test_bad_optional_timing_does_not_obscure_a_loaded_version(self):
        self.turn('one')
        with learning.connection(self.config) as db:
            attempt, = db.execute('SELECT id FROM outcome_attempts').fetchone()
            db.execute("INSERT OR REPLACE INTO request_timings(id,attempt,source,owner,sample) "
                       "VALUES('example',?,'turn',NULL,CAST(X'80' AS TEXT))", (attempt,))
        row, = self.cli('status')['current_assessment']['versions']
        self.assertEqual(row['loaded_tasks'], 1)
        self.assertEqual(row['models'], {'unknown': 1})
        self.assertIsNone(row['resources']['cost_usd']['total'])

    def test_foreground_work_even_when_due_cannot_send_a_background_judgment(self):
        from scripts import learning_worker

        self.opt_in()
        self.turn('first')
        with (patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model,
              patch('scripts.learning_worker.run_model', side_effect=self.fail),
              patch('scripts.learning_history_repeated.run_model', side_effect=self.fail),
              patch('scripts.runtime.run_model', side_effect=self.fail),
              patch('scripts.learning_batch._plan', return_value=[])):
            report = learning_worker.work(self.config)
            self.assertEqual(report['trigger']['kind'], 'scheduled')
            self.assertNotIn('benefit_judge', report)
            model.assert_not_called()

    def test_withdrawal_while_collecting_evidence_stops_dispatch(self):
        self.check_withdrawal(False, 'withdrawn')

    def test_withdrawal_while_collecting_evidence_stops_commit(self):
        self.check_withdrawal(True, 'discarded')

    def check_withdrawal(self, after_call, state):
        from scripts import learning_benefit_judge as judge

        self.opt_in()
        self.turn('first')
        current = self.config
        collect = judge._items

        def withdraw(*args, **kwargs):
            nonlocal current
            for item in collect(*args, **kwargs):
                if kwargs.get('focus') and model.called == after_call:
                    current = None
                yield item

        with (patch.object(judge, '_items', side_effect=withdraw),
              patch.object(judge, 'run_model', side_effect=self.judge) as model):
            self.assertEqual(self.pending(reload_config=lambda: current)['results'], {state: 1})
            self.assertEqual(model.call_count, int(after_call))
            self.assertEqual(self.summary()['versions'][0]['applied_tasks'], 0)

    def test_only_the_instruction_bytes_in_the_loaded_tree_can_be_sent(self):
        self.opt_in()
        self.turn('first')
        read = learning.read_regular
        skill = self.project / '.agents/skills/ledger/SKILL.md'

        def different_revision(path, **kw):
            if path == skill:
                return b'Instruction from another revision.', 0o644
            return read(path, **kw)

        with (patch.object(learning, 'read_regular', side_effect=different_revision),
              patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model):
            self.assertEqual(self.pending()['results'], {})
            model.assert_not_called()

    def test_protected_json_is_independent_of_key_and_row_order(self):
        self.automation['cases'] = {'ledger': {'train': 'train.json', 'holdout': 'holdout.json'}}
        expected = [{'row': 42, 'qty': 11}, {'row': 31, 'qty': 27}]
        for split, prompt in [('train', 'Collect yellow widgets.'), ('holdout', 'Find the copper bins.')]:
            write_json(self.project / f'{split}.json',
                       {'evals': [{'id': split, 'prompt': prompt, 'expectations': ['Include the count.'],
                                   'checks': [{'type': 'json_multiset_equals', 'file': 'bins.json',
                                               'text': 'Both bins are present.', 'value': expected}]}]})
        self.opt_in()
        self.turn('keys', answer='Report ' + json.dumps(expected, sort_keys=True))
        self.turn('rows', answer=json.dumps(expected[::-1]))
        self.turn('both', answer=json.dumps(expected[::-1], sort_keys=True))
        self.turn('different', answer='Report [{"row": 31, "qty": 56}]')
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.assertEqual(model.call_count, 1)
            self.assertIn('56', model.call_args.args[0])

    def test_only_the_scheduled_empty_hermes_scan_can_run_the_judge(self):
        from scripts import learning_batch, learning_dispatch, learning_profile, learning_task_receipts, learning_worker

        self.opt_in(harnesses=['codex', 'hermes'])
        profile = self.home / 'hermes-profile'
        profile.mkdir()
        self.cli('enable', profile, '--auto-import')
        self.turn('one', client='hermes', profile=profile)
        scope = learning_profile.profile_context(self.project, profile)

        def fresh():
            return learning_profile.profile_policy(scope)

        config = fresh()
        with (learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True),
              patch('scripts.learning_batch._plan', return_value=[]) as plan,
              patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model):
            scheduled = learning_batch.run_batch(config, db, reload_config=fresh)
            self.assertEqual(scheduled['status'], 'no_evidence')
            db.executescript(learning_task_receipts.SCHEMA)
            db.execute("INSERT INTO task_wakes VALUES ('policy','family','binding','example',1)")
            db.commit()
            pair = learning_batch.run_batch(config, db, reload_config=fresh)
            self.assertEqual(pair['status'], 'no_evidence')
            self.assertTrue(plan.call_args.kwargs['pair_only'])
            learning_worker._assess_due(config, db, pair, fresh)
            model.assert_not_called()
            self.assertNotIn('benefit_judge', pair)
            learning_worker._assess_due(config, db, scheduled, fresh)
            self.assertEqual(scheduled['benefit_judge']['results'], {'judged': 1})
            model.assert_called_once()

    def test_escaped_json_holdout_in_a_formatted_answer(self):
        from scripts.learning_benefit_judge import _protected

        result = {'bin': 'Север', 'total': 7}
        held = _protected([{'id': 'case', 'prompt': 'Read the entries.',
                            'checks': [{'type': 'json_equals', 'value': result}]}])
        for escaped in (False, True):
            with self.subTest(escaped=escaped):
                self.assertTrue(held('Result ' + json.dumps(result, ensure_ascii=escaped)))
                self.assertTrue(held('The location was ' + json.dumps({'location': 'Север'}, ensure_ascii=escaped)))
                self.assertFalse(held('Another run ' + json.dumps({'bin': 'Юг'}, ensure_ascii=escaped)))

    def test_a_failed_joint_check_cannot_be_turned_into_an_individual_success(self):
        from scripts import learning_journal

        self.opt_in()
        other = self.project / '.agents/skills/summary/SKILL.md'
        other.write_text(other.read_text().replace('Label the two counts Approved and Pending.', 'Use a bullet list.'))
        self.inventory = sorted(learning.source_inventory(self.config), key=lambda x: x['path'])
        self.turn('two', count=2)
        with learning.connection(self.config) as db:
            attempt, = db.execute('SELECT id FROM outcome_attempts').fetchone()
            learning_journal._event(db, attempt, learning_journal._digest('joint', 'artifact'),
                                    'verdict', 'artifact', 'failure', artifact='a' * 64)
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge):
            self.assertEqual(self.pending()['results'], {'judged': 1, 'invalid': 1})
        rows = {r['name']: r for r in self.summary()['versions']}
        ledger = rows['ledger']
        self.assertEqual(ledger['applied_tasks'], 1)
        self.assertEqual(ledger['first_pass'], 0)
        self.assertEqual(ledger['conflicts'], 1)
        self.assertEqual(ledger['instruction_effects']['helped'], 0)
        self.assertEqual(rows['summary']['measured_tasks'], 0)

    def test_contradictory_checks_of_one_joint_delivery_do_not_establish_a_win(self):
        from scripts import learning_assessment

        self.turn('shared', count=2)
        with learning.connection(self.config) as db:
            group, = learning_assessment.attempts(db, self.config)
        attempt, = group
        receipts = sorted(attempt['reads'])
        reviews = {
            (attempt['id'], *receipt): [{'id': str(i), 'applied': True, 'method': 'judge',
                                         'task_outcome': verdict, 'instruction_effect': 'helped' if not i else 'harmed'}]
            for i, (receipt, verdict) in enumerate(zip(receipts, ('success', 'failure')))
        }
        for receipt in receipts:
            task = learning_assessment._task(group, receipt, 'codex_cli', reviews)
            self.assertTrue(task['conflict'])
            self.assertEqual(task['task_outcome'], 'unknown')
            self.assertEqual(task['instruction_effect'], 'unknown')
            self.assertTrue({'0', '1'} <= set(task['event_ids']))

    def test_judge_withholds_a_turn_when_decoding_json_changes_redaction(self):
        self.opt_in()
        self.turn('answer', answer=r'{"note": "fixture\u0040example.invalid"}')
        self.turn('question', prompt=r'{"note": "https\u003a//example.invalid/file"}')
        self.turn('literal-answer', answer='{"note": "fixture@example.invalid"}')
        self.turn('literal-question', prompt='{"note": "https://example.invalid/file"}')
        # A long answer has already gone through the history formatter
        # before the judge reads it. It must not become a new eligible task.
        self.turn('extended', answer='Details. ' * 90 + r'{"note": "fixture\u0040example.invalid"}')
        self.turn('ordinary', prompt=json.dumps({'note': 'Итоги по ведомости'}))
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.assertEqual(model.call_count, 1)
            self.assertNotIn('example.invalid', model.call_args.args[0])
            request = json.loads(model.call_args.args[0].splitlines()[-1])['request']
            self.assertEqual(json.loads(request), {'note': 'Итоги по ведомости'})
            self.assertTrue(model.call_args.kwargs.get('isolated_judge'))

    def test_json_masking_upgrade_does_not_repeat_an_earlier_judgment(self):
        self.opt_in()
        answer = 'Approved 8, Pending 7. ' + json.dumps({'note': 'https://example.invalid/file\nTotals'})
        self.turn('earlier', answer=answer)

        def previous(text, held):
            return 'Approved 8, Pending 7. {"note": "[redacted]"}' if text == answer else text.strip()

        def quote_totals(prompt, output, model, **options):
            run = self.judge(prompt, output, model, **options)
            path = output / 'response.txt'
            write_json(path, {**json.loads(path.read_text()), 'result': 'Approved 8, Pending 7.'})
            return run

        with patch('scripts.learning_benefit_judge.run_model', side_effect=quote_totals) as model:
            with patch('scripts.learning_benefit_judge._judge_text', side_effect=previous):
                self.assertEqual(self.pending()['results'], {'judged': 1})
            with learning.connection(self.config) as db:
                saved, = db.execute('SELECT * FROM benefit_jobs')
                self.assertIsNotNone(saved['decision'])
            self.assertEqual(self.pending()['results'], {})
            self.assertEqual(model.call_count, 1)
            # The journal retains the charge and verdict. It cannot certify
            # a different excerpt after the representation changed.
            self.assertEqual(self.summary()['versions'][0]['measured_tasks'], 0)
            with learning.connection(self.config) as db:
                self.assertEqual(db.execute('SELECT * FROM benefit_jobs').fetchall(), [saved])

    def test_isolated_judgment_requires_a_structured_text_only_request(self):
        from scripts import runtime

        with self.assertRaisesRegex(ValueError, 'isolated judge'):
            runtime._run_once('unrelated', self.project / 'absent', 'fixture',
                              harness='codex', mode='quality', isolated_judge=True)
        self.assertFalse((self.project / 'absent').exists())

    def test_isolation_request_reaches_the_codex_adapter_only_for_the_assessment(self):
        from scripts import learning_benefit_judge, learning_dispatch, runtime

        with (learning.connection(self.config) as db, learning_dispatch.automatic(self.config, db, background=True),
              patch.dict(os.environ, {'SKILLCRAFT_TEMP': str(self.home)}),
              patch.object(learning_dispatch, 'run', side_effect=InterruptedError('before dispatch')) as adapter):
            for isolated in (False, True):
                with self.assertRaisesRegex(InterruptedError, 'before dispatch'):
                    runtime._run_once('Example', self.config['state'] / str(isolated), 'test-model', mode='judge',
                                      harness='codex', text_only=True, isolated_judge=isolated,
                                      output_schema=learning_benefit_judge._SCHEMA)
                request = adapter.call_args.args[1]
                self.assertIs(request.get('isolated_judge', False), isolated)
                self.assertTrue(request['text_only'])

    def test_oversized_prompt_does_not_block_smaller_jobs_or_spend_quota(self):
        from scripts.learning_benefit_judge import _items

        self.install('ledger', 'пример ' * 5000)
        self.opt_in(calls=2, size=64000)
        self.turn('large')
        self.inventory = self.inventory[1:]
        self.turn('small')
        with learning.connection(self.config) as db:
            large, small = [len(item['prompt'].encode()) for item in _items(self.config, db)]
        self.assertGreater(large, 64000)
        self.assertLess(small, 64000)
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge) as model:
            for expected in ({'over_input_limit': 1, 'judged': 1}, {'over_input_limit': 1}):
                self.assertEqual(self.pending()['results'], expected)
                model.assert_called_once()
                usage = self.summary()['judge']
                self.assertEqual(usage['input_bytes_24h'], small)
                self.assertEqual(usage['states'], {'over_input_limit': 1, 'judged': 1})
            self.opt_in(calls=2, size=large + small - 1)
            self.assertEqual(self.pending()['results'], {'budget_exhausted': 1})
            model.assert_called_once()
            self.opt_in(calls=2, size=large + small)
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.assertEqual(model.call_count, 2)
            self.assertEqual(self.summary()['judge']['input_bytes_24h'], large + small)

    def test_prompts_larger_than_the_worker_limit_are_not_queued(self):
        from scripts import learning_benefit_judge as judge

        path = self.install('ledger', 'a ' * 63500)
        self.assertLess((path / 'SKILL.md').stat().st_size, 128000)
        self.opt_in(size=200000)
        self.turn('large', prompt='Show the two totals for the supplied account ledger. ' * 12)
        with learning.connection(self.config) as db, patch.object(judge, '_PROMPT', ''):
            data, = judge._items(self.config, db)
        self.assertGreater(len((judge._PROMPT + data['prompt']).encode()), 128000)
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.fail):
            self.assertEqual(self.pending()['results'], {})
        self.assertEqual(self.summary()['judge']['states'], {})
        self.assertEqual(self.summary()['judge']['input_bytes_24h'], 0)

    def test_independent_assessments_from_two_approved_profiles_do_not_overwrite_each_other(self):
        def disagree(prompt, output, model, **kwargs):
            result = self.judge(prompt, output, model, **kwargs)
            path = output / 'response.txt'
            write_json(path, dict(json.loads(path.read_text()), task_outcome='failure', instruction_effect='harmed'))
            return result

        self.opt_in()
        self.turn('one')
        with patch('scripts.learning_benefit_judge.run_model', side_effect=self.judge):
            self.assertEqual(self.pending()['results'], {'judged': 1})
        self.automation['harnesses']['codex']['model'] = 'another-test-model'
        self.enable()
        with patch('scripts.learning_benefit_judge.run_model', side_effect=disagree) as judge:
            self.assertEqual(self.pending()['results'], {'judged': 1})
            self.assertEqual(self.pending()['results'], {})
            judge.assert_called_once()
        row, = self.summary()['versions']
        self.assertEqual((row['loaded_tasks'], row['conflicts'], row['measured_tasks']), (1, 1, 0))
        self.assertEqual({c['task_outcome'] for c in row['recent'][0]['independent_checks']}, {'failure', 'success'})
        self.assertEqual(self.summary()['judge']['calls_24h'], 2)
