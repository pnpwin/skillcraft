import io
from hashlib import sha256
import json
import shutil
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import learning
from scripts.learning_after_turn import EXPERIENCE_WITNESS_PREFIX
from scripts.learning_batch import _ensure_schema, _filter_reflection_holdout, _load_approved_splits, run_batch
from scripts.learning_candidates import apply_candidate, stage_candidate
from scripts.learning_reflection import _draft, _holdout_cases, _without_holdout, approved_cases
from scripts.utils import parse_frontmatter, write_json


class LearningExperienceTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.home / 'project'
        self.project.mkdir()
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.dict('os.environ', {learning.INTERNAL: '0'}))
        self.wake = self.enterContext(patch.object(learning, 'wake'))
        self.skill = self.project / '.agents/skills/report-rows'
        self.skill.mkdir(parents=True)
        self.original = '---\nname: report-rows\ndescription: Report rows from a supplied JSON table.\n---\nWrite all rows to the report.\n'
        (self.skill / 'SKILL.md').write_text(self.original)
        (self.project / 'evals').mkdir()
        (self.project / 'outputs').mkdir()
        self.cases = {}
        for case, values in [('case-a', [1, 2, 3]), ('case-b', [4, 5, 6]),
                             ('case-c', [10, 11, 12]), ('holdout', [7, 8, 9])]:
            write_json(self.project / 'evals' / f'{case}.json', values)
            self.cases[case] = {
                'id': case, 'prompt': f'Write a report of all rows in {case}.json. [skillcraft-case:{case}]',
                'expectations': ['Include the complete row multiset.'],
                'files': [{'source': f'evals/{case}.json', 'destination': f'{case}.json'}],
                'checks': [{'text': 'Include the complete row multiset.', 'type': 'json_multiset_equals',
                            'file': 'report.json', 'value': values}],
            }
        write_json(self.project / 'evals/train.json', {'evals': [self.cases[key] for key in ('case-a', 'case-b', 'case-c')]})
        reference = self.skill / 'references' / 'holdout-fixture.txt'
        reference.parent.mkdir()
        reference.write_text('SC_PRIVATE_HOLDOUT_FIXTURE_CANARY')
        self.cases['holdout']['files'].append(
            {'source': reference.relative_to(self.project).as_posix(), 'destination': 'holdout-fixture.txt'},
        )
        write_json(self.project / 'evals/holdout.json', {'evals': [self.cases['holdout']]})
        write_json(self.project / learning.CONFIG, {
            'schema_version': 1, 'enabled': True, 'selection': 'all',
            'automation': {
                'create': True, 'improve': True, 'reflect': True, 'auto_apply': True,
                'ab_before_apply': False, 'harnesses': {'codex': {'model': 'offline-test-model'}},
                'cases': {'report-rows': {'train': 'evals/train.json', 'holdout': 'evals/holdout.json'}},
            },
        })
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)

    def capture(self, case, session, helpers, *, prompt=None, repair_answer=None,
                harness='codex', hermes_home=None, observed_writer=True, complete_projection=True):
        row = self.cases[case]
        values = row['checks'][0]['value']
        for attempt, data in enumerate((values[:-1], values)):
            turn = f'{case}-{attempt}'
            learning.observe(self.project, harness, session, turn, 'user', prompt or row['prompt'], [],
                             hermes_home=hermes_home)
            write_json(self.project / 'outputs' / row['checks'][0]['file'], data)
            answer = ('I wrote the first rows.' if attempt == 0 else
                      repair_answer or 'I compared the output row IDs with the input and wrote the missing row.')
            command = (f"jq '{'.' if attempt else '.[:-1]'}' evals/{case}.json > outputs/{row['checks'][0]['file']}"
                       if observed_writer else 'cat evals/train.json')
            events = [{
                'id': f'{session}-{turn}', 'tool': 'terminal', 'status': 'ok', 'completed': True,
                'native_command': {'command': command, 'output': '', 'cwd': str(self.project),
                                   'exit_code': 0, 'start': 1, 'end': 2},
            }]
            if not complete_projection:
                events.append({'tool': 'terminal', 'status': 'unknown'})
            learning.observe(self.project, harness, session, turn, 'assistant', answer, helpers,
                             hermes_home=hermes_home, tool_events=events)

    def test_periodic_improve_backfills_verified_experience_from_a_manual_skill(self):
        from scripts.learning_periodic import run_review

        inventory = learning.source_inventory(self.config)
        with patch('scripts.learning_experience.enqueue', return_value=False):
            self.capture('case-a', 'first', inventory)
            self.capture('case-b', 'second', inventory)
            self.capture('holdout', 'protected', inventory)
        with learning.connection(self.config) as db:
            self.assertEqual([], self.queued(db))
            item, = run_review(self.config, db, 1)['items']
            self.assertEqual('active_evidence', item['review_kind'])
            self.assertEqual(4, item['experience_observations'])
            self.assertEqual(1, item['reflect_queue']['enqueued'])
            queued, = self.queued(db)
            rows = db.execute(
                'SELECT case_id FROM observations WHERE id IN (SELECT value FROM json_each(?))',
                (queued['row_ids'],),
            ).fetchall()
            self.assertEqual(['case-a', 'case-a', 'case-b', 'case-b'], sorted(row['case_id'] for row in rows))
            self.assertEqual('empty', run_review(self.config, db, 2)['status'])
            self.assertEqual(1, len(self.queued(db)))

    def test_exact_case_background_writes_cannot_supply_a_repair_hypothesis(self):
        helpers = learning.source_inventory(self.config)
        self.capture('case-a', 'verified', helpers)
        self.capture('case-b', 'background', helpers, observed_writer=False)
        with learning.connection(self.config) as db:
            self.assert_only_fixed_check(db, 'case-a')

    def test_exact_case_requires_complete_native_tool_projection(self):
        helpers = learning.source_inventory(self.config)
        self.capture('case-a', 'verified', helpers)
        self.capture('case-b', 'incomplete', helpers, complete_projection=False)
        with learning.connection(self.config) as db:
            self.assert_only_fixed_check(db, 'case-a')

    def assert_only_fixed_check(self, db, case):
        from scripts.learning_experience import approved_cohort

        queued, = self.queued(db)
        self.assertIsNone(queued['attempt_batch_id'])
        rows = db.execute('SELECT * FROM observations WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id',
                          (queued['row_ids'],)).fetchall()
        self.assertEqual([(r['case_id'], r['kind']) for r in rows], [(case, 'failure'), (case, 'correction')])
        single, = approved_cohort(self.config, db, rows, queued['witness'])
        self.assertEqual(set(single['verified_repair_check']), {'type', 'sha256'})

    def queued(self, db):
        return db.execute('SELECT * FROM after_turn_queue WHERE instr(witness,?)=1',
                          (EXPERIENCE_WITNESS_PREFIX,)).fetchall()

    def enable_native_inspections(self, *, distinct_outputs=False):
        for case, row in self.cases.items():
            row['native_artifact'] = True
            if distinct_outputs:
                row['checks'][0]['file'] = f'{case}-report.json'
        write_json(self.project / 'evals/train.json',
                   {'evals': [self.cases[name] for name in ('case-a', 'case-b', 'case-c')]})
        write_json(self.project / 'evals/holdout.json', {'evals': [self.cases['holdout']]})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)

    def capture_inspection(self, case, session, *, tamper=None, add_late_tool=False, unchanged_output=False,
                           outcomes=(False, True), automatic=False, writer_case=None, report_rows=None):
        row = self.cases[case]
        topic = 'report-rows'
        values = report_rows if report_rows is not None else row['checks'][0]['value']
        output = self.project / 'outputs' / row['checks'][0]['file']
        launcher = str(Path(learning.__file__).resolve())

        def terminal(identity, start, command, output='', *, exit_code=0):
            return {'id': identity, 'tool': 'command', 'status': 'ok' if exit_code == 0 else 'error', 'completed': True,
                    'native_command': {'command': command, 'output': output, 'cwd': str(self.project),
                                       'exit_code': exit_code, 'start': start, 'end': start + 1}}

        def inspection(identity, start, phase):
            check = learning.verify_artifact(self.project, topic=topic, case_id=case, inspect=phase)
            if tamper == phase and phase == 'after':
                check['passed'] = not check['passed']
            return terminal(identity, start,
                            [sys.executable, '-I', '-B', launcher, 'verify-artifact', str(self.project),
                             '--topic', topic, '--case', case, '--inspect', phase], json.dumps(check))

        for attempt, succeeds in enumerate(outcomes):
            data = values if succeeds else values[:-1]
            turn = f'{case}-{attempt}'
            token = f'{session}-{turn}'
            if unchanged_output:
                write_json(output, data)
            learning.observe(self.project, 'codex', session, turn, 'user', 'Check the prepared index.', [])
            events = [] if automatic else [inspection(f'{token}-before', 1, 'before')]
            write_json(output, data)
            if automatic:
                jq_filter = '.' if report_rows is None else '.schedule | map({case: .[0], repeat: .[1], arm: .[2]})'
                if not succeeds:
                    jq_filter += ' | .[:-1]'
                writer = f"jq '{jq_filter}' evals/{writer_case or case}.json > outputs/{output.name}"
            else:
                writer = f'cp current.json outputs/{output.name}'
            events.append(terminal(f'{token}-writer', 3, writer))
            if not automatic:
                events.append(inspection(f'{token}-after', 5, 'after'))
            if add_late_tool:
                if automatic:
                    check = f"jq -e --slurpfile manifest evals/{case}.json '. == $manifest[0]' outputs/{output.name}"
                    events.append(terminal(f'{token}-late', 7, check, exit_code=0 if succeeds else 1))
                else:
                    events.append(terminal(f'{token}-late', 7, 'ls outputs'))
            helpers = learning.source_inventory(self.config)
            learning.observe(self.project, 'codex', session, turn, 'assistant', 'I checked the saved rows.',
                             helpers, tool_events=events)

    def test_native_inspections_discover_untagged_repairs_and_deduplicate_reflect(self):
        self.enable_native_inspections()
        self.capture_inspection('case-a', 'first')
        self.capture_inspection('case-a', 'same-input')
        with learning.connection(self.config) as db:
            self.assert_only_fixed_check(db, 'case-a')
        self.capture_inspection('case-b', 'second')
        self.capture_inspection('case-b', 'replayed-input')
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            ids = json.loads(queued['row_ids'])
            self.assertEqual(len(ids), 4)
            rows = db.execute('SELECT kind,details FROM observations WHERE id IN (?,?,?,?) ORDER BY id',
                              ids).fetchall()
            self.assertEqual([row['kind'] for row in rows], ['failure', 'correction'] * 2)
            self.assertTrue(all(len(json.loads(row['details'])['proof']['inspection_event_hashes']) == 2
                                for row in rows))
            self.assertTrue(all('Check the prepared index.' not in row['details'] for row in rows))
            self.assertTrue(all('I checked the saved rows.' not in row['details'] for row in rows))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM artifact_inspection_windows').fetchone()[0], 0)
        result = learning.verify_artifact(self.project, 'codex', 'replayed-input', 'case-b-1')
        self.assertTrue(result['verified'])
        self.assertFalse(result['inserted'])
        self.assertFalse(self.config['automation']['ab_before_apply'])

    def test_untrusted_inspection_verdict_and_later_commands_cannot_supply_a_repair(self):
        self.enable_native_inspections(distinct_outputs=True)
        self.capture_inspection('case-a', 'altered', tamper='after')
        self.capture_inspection('case-b', 'later', add_late_tool=True)
        self.capture_inspection('case-c', 'unchanged', unchanged_output=True)
        self.capture_inspection('holdout', 'excluded')
        with learning.connection(self.config) as db:
            self.assertEqual(self.queued(db), [])
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM observations WHERE json_type(details,'$.proof')='object'").fetchone()[0], 0)

    def test_native_report_writes_are_checked_and_queued_without_inspection_commands(self):
        self.enable_native_inspections(distinct_outputs=True)
        self.capture_inspection('case-a', 'first', automatic=True, add_late_tool=True)
        self.capture_inspection('case-a', 'same-input-fork', automatic=True)
        with learning.connection(self.config) as db:
            self.assert_only_fixed_check(db, 'case-a')
        self.capture_inspection('case-b', 'second', automatic=True, add_late_tool=True)
        self.capture_inspection('case-b', 'repeat', automatic=True)
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            ids = json.loads(queued['row_ids'])
            rows = db.execute('SELECT kind,session,details FROM observations WHERE id IN (?,?,?,?) ORDER BY id',
                              ids).fetchall()
            self.assertEqual([row['kind'] for row in rows], ['failure', 'correction'] * 2)
            self.assertEqual([row['session'] for row in rows], ['first', 'first', 'second', 'second'])
            self.assertTrue(all(len(json.loads(row['details'])['proof']['artifact_write_event_hashes']) == 1
                                for row in rows))
            self.assertTrue(all(len(json.loads(row['details'])['proof']['artifact_write_input_hashes']) == 1
                                for row in rows))
            self.assertTrue(all('inspection_event_hashes' not in row['details'] for row in rows))
        repeat = learning.verify_artifact(self.project, 'codex', 'repeat', 'case-b-1')
        self.assertTrue(repeat['verified'])
        self.assertFalse(repeat['inserted'])

    def test_native_report_write_does_not_choose_between_cases_sharing_the_output(self):
        self.enable_native_inspections()
        self.capture_inspection('case-a', 'ambiguous', automatic=True)
        with learning.connection(self.config) as db:
            self.assertEqual(self.queued(db), [])
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM observations WHERE json_type(details,'$.proof')='object'").fetchone()[0], 0)

    def test_independent_inputs_in_one_session_can_queue_reflect(self):
        self.enable_native_inspections(distinct_outputs=True)
        self.capture_inspection('case-a', 'shared-session', automatic=True, add_late_tool=True)
        with learning.connection(self.config) as db:
            self.assert_only_fixed_check(db, 'case-a')
        self.capture_inspection('case-b', 'shared-session', automatic=True, add_late_tool=True)
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            rows = db.execute(
                'SELECT session,case_id,kind FROM observations '
                'WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id', (queued['row_ids'],),
            )
            self.assertEqual([tuple(row) for row in rows], [
                ('shared-session', 'case-a', 'failure'), ('shared-session', 'case-a', 'correction'),
                ('shared-session', 'case-b', 'failure'), ('shared-session', 'case-b', 'correction'),
            ])

    def test_projected_schedule_keeps_holdout_rows_out_of_reflect_after_manifest_reformatting(self):
        reports = {}
        fields = ['case', 'repeat', 'arm']
        for case, row in self.cases.items():
            data_case = 'case-c' if case == 'holdout' else case
            schedule = [[data_case, repeat, 'A'] for repeat in range(1, 4)]
            reports[case] = [dict(zip(fields, values, strict=True)) for values in schedule]
            if case == 'holdout':
                schedule.reverse()
                row['files'][0] = {'source': 'evals/holdout-input.json', 'destination': 'holdout-input.json'}
            fixture = self.project / row['files'][0]['source']
            write_json(fixture, {'schedule': schedule, 'label': case})
            check = row['checks'][0]
            check.pop('value')
            check.update(type='json_multiset_matches_input', row_fields=fields,
                         input={'file': fixture.name, 'path': ['schedule']})
        self.enable_native_inspections(distinct_outputs=True)
        for case in ('case-a', 'case-c'):
            self.capture_inspection(case, case, automatic=True, report_rows=reports[case])
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            rows = db.execute('SELECT case_id FROM observations WHERE id IN (SELECT value FROM json_each(?)) '
                              'ORDER BY id', (queued['row_ids'],))
            self.assertEqual([row['case_id'] for row in rows], ['case-a', 'case-a'])
            relabeled = db.execute("SELECT * FROM observations WHERE case_id='case-c' "
                                   "AND json_type(details,'$.proof')='object'").fetchall()
            self.assertEqual(len(relabeled), 2)
            self.assertEqual(_without_holdout(db, relabeled, _holdout_cases(self.config, db), config=self.config), [])
        splits = self.config['automation_inputs']['cases']['report-rows']
        self.assertIsNone(_load_approved_splits(self.config, splits))
        with self.assertRaisesRegex(ValueError, 'Training and holdout schedules overlap'):
            approved_cases(self.config, 'report-rows', {'source_path': str(self.skill)})
        self.capture_inspection('case-b', 'case-b', automatic=True, report_rows=reports['case-b'])
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            ids = json.loads(queued['row_ids'])
            observations = db.execute('SELECT case_id, kind FROM observations WHERE id IN (?,?,?,?) ORDER BY id', ids)
            self.assertEqual([tuple(row) for row in observations],
                             [('case-a', 'failure'), ('case-a', 'correction'),
                              ('case-b', 'failure'), ('case-b', 'correction')])

    def test_native_report_write_rejects_wrong_input_even_with_the_exact_case_prompt(self):
        self.cases['case-a']['prompt'] = 'Check the prepared index.'
        self.enable_native_inspections(distinct_outputs=True)
        self.capture_inspection('case-a', 'wrong-input', automatic=True, writer_case='case-b')
        with learning.connection(self.config) as db:
            self.assertEqual(self.queued(db), [])
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM observations WHERE json_type(details,'$.proof')='object'").fetchone()[0], 0)

    def test_generic_relation_excludes_reformatted_holdout_from_reflect(self):
        schedules = {'case-a': [1, 2, 2], 'case-b': [7, 7, 8], 'case-c': [7, 8, 8], 'holdout': [8, 8, 7]}
        for case, values in schedules.items():
            fixture = self.project / 'evals' / f'{case}-input.json'
            fixture.write_text(json.dumps({'schedule': values, 'label': case}, indent=2 if case == 'holdout' else None))
            self.cases[case]['files'][0] = {'source': fixture.relative_to(self.project).as_posix(),
                                           'destination': fixture.name}
            check = self.cases[case]['checks'][0]
            check.pop('value')
            check.update(type='json_multiset_matches_input', input={'file': fixture.name, 'path': ['schedule']})
        self.enable_native_inspections(distinct_outputs=True)
        approval = self.config['state'] / 'enabled'
        before = approval.read_bytes()
        stored_holdout = self.config['automation_inputs']['cases']['report-rows']['holdout']
        self.assertNotIn('input_rows_sha256', stored_holdout)
        self.capture_inspection('case-a', 'first', report_rows=schedules['case-a'])
        self.capture_inspection('case-c', 'alias', report_rows=schedules['case-c'])
        with learning.connection(self.config) as db:
            from scripts.learning_observations import save_feedback

            protected = db.execute("SELECT * FROM observations WHERE case_id='case-c' "
                                   "AND json_type(details,'$.proof')='object'").fetchall()
            self.assertEqual(len(protected), 2)
            save_feedback(db, 'codex', 'alias', 'review', 'case-c-1',
                          'Always keep every confirmed row in the saved index.', 'correction', reflect=True)
            feedback, = db.execute("SELECT * FROM observations WHERE session='alias' "
                                   "AND json_extract(details,'$.review_turn')='review'")
            holdout = _holdout_cases(self.config, db)
            self.assertEqual(_without_holdout(db, protected, holdout, config=self.config), [])
            self.assertEqual(_without_holdout(db, [feedback], holdout, config=self.config), [])
            self.assertEqual(_filter_reflection_holdout(self.config, db, [*protected, feedback]), [])
            fixture = 'evals/holdout-input.json'
            skill_approval = {
                **self.config, 'automation_inputs': {},
                'approval': {'report-rows': {
                    'datasets': {'holdout': {key: stored_holdout[key] for key in ('path', 'sha256')}},
                    'fixtures': [{'split': 'holdout', 'case_id': 'holdout', 'destination': 'holdout-input.json',
                                  'path': fixture, 'sha256': stored_holdout['fixtures'][fixture]}],
                }},
            }
            self.assertEqual(_without_holdout(db, [feedback], holdout, config=skill_approval), [])
            from scripts.learning_periodic import _evidence as periodic_evidence
            from scripts.learning_observations import derived_cases
            from scripts.learning_worker import _scheduled_session_inputs, _scheduled_training_evidence

            proof_version = protected[0]['version']
            skill_name = protected[0]['skill']
            self.assertEqual((skill_name, proof_version), ('report-rows', feedback['version']))
            for case, source in [('case-c', feedback), ('case-a', db.execute(
                    "SELECT * FROM observations WHERE case_id='case-a' AND kind='failure'").fetchone())]:
                learning.record(db, f'test-projection:{case}', skill_name, proof_version, 'session',
                                source['harness'], source['session'], source['turn'], source['independent'],
                                case, 'correction', f'Projected {case} note.', True)
            periodic = periodic_evidence(db, self.config, skill_name, proof_version)
            self.assertNotIn('case-c', {item['case_id'] for item in periodic})
            self.assertIn('case-a', {item['case_id'] for item in periodic})
            notes = db.execute("SELECT * FROM evidence WHERE witness LIKE 'test-projection:%' ORDER BY id").fetchall()
            for reflect in (True, False):
                settings = {**self.config, 'automation': {**self.config['automation'], 'reflect': reflect}}
                self.assertEqual([item['case_id'] for item in _scheduled_training_evidence(settings, db, notes)],
                                 ['case-a'])
                with patch('scripts.learning_observations.derived_cases', wraps=derived_cases) as derive:
                    _scheduled_session_inputs(settings, db, skill_name, proof_version, notes)
                self.assertEqual({row['case_id'] for row in derive.call_args.args[0]}, {'case-a'})
            queued, = self.queued(db)
            rows = db.execute('SELECT case_id FROM observations WHERE id IN (SELECT value FROM json_each(?)) '
                              'ORDER BY id', (queued['row_ids'],))
            self.assertEqual([row['case_id'] for row in rows], ['case-a', 'case-a'])
        self.capture_inspection('case-b', 'second', report_rows=schedules['case-b'])
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            rows = db.execute('SELECT case_id FROM observations WHERE id IN (SELECT value FROM json_each(?)) '
                              'ORDER BY id', (queued['row_ids'],))
            self.assertEqual([row['case_id'] for row in rows], ['case-a', 'case-a', 'case-b', 'case-b'])
            self.defer_scheduled_batch(db)
            write_json(self.project / 'evals/holdout-input.json', {'schedule': [100]})
            with patch('scripts.runtime.run_model') as model:
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            model.assert_not_called()
            self.assertEqual(report['items'][0]['result']['status'], 'reflection_preflight_error')
        self.assertEqual(approval.read_bytes(), before)

    def test_large_approved_holdout_manifest_remains_readable_for_row_protection(self):
        from scripts.learning_experience import protected_row_hashes
        from scripts.learning_observations import MAX_ARTIFACT_BYTES

        dataset = self.project / 'evals/holdout.json'
        dataset.write_bytes(b' ' * MAX_ARTIFACT_BYTES + dataset.read_bytes())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.assertEqual(protected_row_hashes(learning.config_for(self.project)), set())

    def test_native_inspections_skip_a_train_scope_with_a_holdout_alias(self):
        self.cases['holdout']['files'].append({'source': 'evals/case-a.json', 'destination': 'shadow.json'})
        self.enable_native_inspections()
        self.capture_inspection('case-a', 'protected-copy')
        with learning.connection(self.config) as db:
            self.assertEqual(self.queued(db), [])
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM observations WHERE json_type(details,'$.proof')='object'").fetchone()[0], 0)

    def test_native_inspection_recheck_cannot_relabel_an_old_success_as_a_repair(self):
        self.enable_native_inspections()
        self.capture_inspection('case-a', 'earlier', outcomes=(True,))
        self.capture_inspection('case-a', 'later', outcomes=(False,))
        write_json(self.project / 'outputs/report.json', self.cases['case-a']['checks'][0]['value'])
        replay = learning.verify_artifact(self.project, 'codex', 'earlier', 'case-a-0')
        self.assertTrue(replay['verified'])
        self.assertFalse(replay['inserted'])
        self.assertEqual(replay['kind'], 'success')
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='correction'").fetchone()[0], 0)

    def defer_scheduled_batch(self, db):
        _ensure_schema(db)
        db.execute(
            "INSERT OR REPLACE INTO learning_automation_schedule(id,next_due_at,updated_at) VALUES(1,?,?)",
            ('2099-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
        )
        db.commit()

    def capture_tool_recovery(self, case, session, helpers, *, failure=None, recovery=None, later_tool=None):
        row = self.cases[case]
        turn = f'{case}-report'
        learning.observe(self.project, 'codex', session, turn, 'user', row['prompt'], [])
        write_json(self.project / 'outputs/report.json', row['checks'][0]['value'])
        events = [
            {'id': f'{session}-{turn}-failed', 'tool': 'command', 'status': 'error', 'completed': True,
             'native_command': {'command': "python3 -c \"from pathlib import Path; "
                                           "Path('outputs/report.json').write_text('UNRECORDED_SCRIPT')\"",
                                'output': 'xcode-select: error: No developer tools were found. UNRECORDED_DIAGNOSTIC',
                                'start': 1, 'end': 2, 'exit_code': 1, 'cwd': str(self.project)}},
            {'id': f'{session}-{turn}-fixed', 'tool': 'command', 'status': 'ok', 'completed': True,
             'native_command': {'command': ['zsh', '-lc', "jq . evals/" + case + '.json > outputs/report.json'],
                                'output': '', 'start': 3, 'end': 4, 'exit_code': 0, 'cwd': str(self.project)}},
        ]
        for event, changes in zip(events, (failure, recovery), strict=True):
            if changes:
                event['native_command'].update(changes)
        if later_tool:
            events.append({'id': f'{session}-{turn}-later', 'tool': later_tool,
                           'status': 'ok', 'completed': True})
        learning.observe(self.project, 'codex', session, turn, 'assistant', 'I wrote the complete report.', helpers,
                         tool_events=events)

    def test_verified_tool_recovery_reaches_ordinary_reflect_once_without_raw_commands(self):
        inventory = learning.source_inventory(self.config)
        self.capture_tool_recovery('case-a', 'first', inventory)
        self.capture_tool_recovery('case-a', 'same-input-fork', inventory)
        with learning.connection(self.config) as db:
            self.assertEqual([], self.queued(db))
        self.capture_tool_recovery('case-b', 'second', inventory)
        self.capture_tool_recovery('case-b', 'replay', inventory)
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            ids = json.loads(queued['row_ids'])
            selected = db.execute('SELECT kind FROM observations WHERE id IN (?, ?)', ids).fetchall()
            self.assertEqual(['success', 'success'], [row['kind'] for row in selected])
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM observations WHERE kind='failure'").fetchone()[0])
            details = [row['details'] for row in db.execute("SELECT details FROM observations WHERE kind='tool'")]
            self.assertTrue(all('native_command' not in row and 'UNRECORDED_' not in row for row in details))
            self.assertTrue(all('command_evidence' in json.loads(row) for row in details))

            prompts = []

            def configured_model(prompt, attempt, model, **options):
                self.assertTrue(options['text_only'])
                self.assertNotIn('UNRECORDED_', prompt)
                prompts.append(prompt)
                attempt.mkdir(parents=True)
                write_json(attempt / 'request.json', {'prompt': prompt, 'harness': 'codex'})
                write_json(attempt / 'run.json', {'status': 'completed'})
                response = {
                    'rule': 'When jq is available in this restricted report environment, start with jq and verify the report.',
                    'applies_when': 'an approved JSON report runs in the observed toolchain environment',
                    'source_ids': ids,
                    'decision': 'draft', 'reason': 'Both checked reports completed through jq.',
                    'matches': ['report-rows'], 'name': '', 'skill_md': '', 'old_text': '', 'new_text': '',
                }
                self.assertIn('For tool recoveries within successful tasks, cite source_id', prompt)
                self.assertIn('reported_missing_developer_tools', prompt)
                self.assertIn('checked_artifact_sha256', prompt)
                write_json(attempt / 'response.txt', response)
                return {'status': 'completed'}

            self.defer_scheduled_batch(db)
            with patch('scripts.runtime.run_model', side_effect=configured_model):
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            self.assertEqual(1, len(prompts), report)
            result = report['items'][0]['result']
            self.assertEqual('awaiting_review', result['status'], result)
            lesson = json.loads(db.execute('SELECT lesson FROM learning_lessons WHERE id=?',
                                           (result['candidate']['lesson_id'],)).fetchone()[0])
            self.assertEqual(set(ids), {row['source_id'] for row in lesson['verified_tool_recoveries']})
            self.assertNotIn('verified_repairs', lesson)
            self.assertEqual('done', self.queued(db)[0]['status'])
        self.assertEqual(self.original, (self.skill / 'SKILL.md').read_text())
        self.assertFalse(learning.config_for(self.project)['automation']['ab_before_apply'])

    def test_tool_recovery_needs_unambiguous_order_and_checked_output(self):
        self.capture_tool_recovery('case-a', 'first', [])
        for label, failure, repair in (
            ('overlap', None, {'start': 1}),
            ('unrelated', None, {'command': 'jq . evals/case-b.json > outputs/unrelated.json'}),
            ('quoted-redirection', None, {'command': "jq '>' outputs/report.json"}),
            ('comment', None, {'command': 'jq . evals/case-b.json # > outputs/report.json'}),
            ('embedded-comment', None, {'command': 'jq . evals/case-b.json > outputs/report.json#other'}),
            ('redirection-glob', None, {'command': 'jq . evals/case-b.json > outputs/report*.json'}),
            ('command-substitution', None, {'command': 'jq . $(cat file-list) > outputs/report.json'}),
            ('python-shell-expansion', {'command': 'python3 -c "from pathlib import Path; '
                                      "Path('outputs/report.json').write_text('$(cat file-list)')\""}, None),
            ('stderr', None, {'command': 'jq . evals/case-b.json 2> outputs/report.json'}),
            ('overwriting-tail', None, {'command': 'jq . evals/case-b.json > outputs/report.json '
                                                   '&& cp another.json outputs/report.json'}),
            ('fallback-error', None, {'exit_code': 1}),
            ('diagnostic-only', {'exit_code': 0}, None),
            ('other-workspace', None, {'cwd': str(self.home)}),
        ):
            self.capture_tool_recovery('case-b', label, [], failure=failure, recovery=repair)
        self.capture_tool_recovery('case-b', 'later-writer', [], later_tool='apply_patch')
        self.capture_tool_recovery('case-b', 'later-unknown-writer', [], later_tool='file/write')
        with learning.connection(self.config) as db:
            self.assertEqual([], self.queued(db))

    def test_native_repair_cohort_flows_through_reflect_and_stays_private(self):
        self.original += '\n```sh\nreportctl verify\n```\n'
        (self.skill / 'SKILL.md').write_text(self.original)
        unrelated = self.skill.parent / 'other-report' / 'SKILL.md'
        unrelated.parent.mkdir()
        unrelated.write_text('---\nname: other-report\ndescription: UNRELATED_CATALOG_CANARY\n---\nUnrelated.\n')
        ordinary = self.home / 'ordinary' / 'report-rows'
        ordinary.mkdir(parents=True)
        (ordinary / 'SKILL.md').write_text(self.original + 'Include the report date.\n')
        stage_candidate(content_path=ordinary, state_dir=self.config['state'], project_root=self.project,
                        name='report-rows', kind='revision', source_path=self.skill, lesson={})
        inventory = learning.source_inventory(self.config)
        self.capture('case-a', 'first', inventory)
        self.capture('case-a', 'fork', inventory)
        with learning.connection(self.config) as db:
            self.assert_only_fixed_check(db, 'case-a')
        self.capture('case-b', 'first', inventory, repair_answer=(
            'I compared the report IDs and wrote the missing row. '
            'Ran curl -u alice:SyntheticCanary123 https://example.invalid.'
        ))
        self.capture('case-b', 'replay', inventory)
        self.assertTrue(self.wake.called)

        prompts = []
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            ids = json.loads(queued['row_ids'])
            self.assertEqual(4, len(ids))

            def configured_model(prompt, attempt, model, **options):
                self.assertTrue(options['text_only'])
                self.assertEqual('offline-test-model', model)
                self.assertNotIn('[skillcraft-case:holdout]', prompt)
                self.assertNotIn('SyntheticCanary123', prompt)
                self.assertNotIn('SC_PRIVATE_HOLDOUT_FIXTURE_CANARY', prompt)
                self.assertNotIn('UNRELATED_CATALOG_CANARY', prompt)
                prompts.append(prompt)
                attempt.mkdir(parents=True)
                write_json(attempt / 'request.json', {'prompt': prompt, 'harness': 'codex'})
                write_json(attempt / 'run.json', {'status': 'completed'})
                response = {
                    'rule': 'Compare the report row IDs and counts against the input before finishing.',
                    'applies_when': 'the report comes from an approved source table',
                    'source_ids': ids,
                    'decision': 'draft', 'reason': 'Both repaired reports covered the full input.',
                    'matches': ['report-rows'], 'name': '', 'skill_md': '', 'old_text': '', 'new_text': '',
                }
                write_json(attempt / 'response.txt', response)
                return {'status': 'completed'}

            self.defer_scheduled_batch(db)
            with patch('scripts.runtime.run_model', side_effect=configured_model):
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
                self.assertEqual(1, len(prompts), report)
                self.assertEqual('awaiting_review', report['items'][0]['result']['status'], report['items'][0]['result'])
                candidate_id = report['items'][0]['result']['candidate']['candidate_id']
                self.assertEqual('done', self.queued(db)[0]['status'])
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
                self.assertEqual('no_evidence', report['status'])
                self.assertEqual(1, len(prompts), report)
            self.assertEqual(1, db.execute('SELECT COUNT(*) FROM after_turn_attempts').fetchone()[0])

        candidate_text = (self.config['state'] / 'candidates' / candidate_id / 'report-rows/SKILL.md').read_text()
        self.assertIn('- **When this applies** '
                      'the report comes from an approved source table\n'
                      '  - **Action** Compare the report row IDs and counts against the input before finishing.',
                      candidate_text)
        self.assertTrue(candidate_text.endswith(parse_frontmatter(self.original, required=True)[1]))
        self.assertNotIn('compare the output row IDs', candidate_text)
        with self.assertRaisesRegex(ValueError, 'independent behavior check'):
            apply_candidate(candidate_id=candidate_id, state_dir=self.config['state'], project_root=self.project)
        self.assertEqual(self.original, (self.skill / 'SKILL.md').read_text())
        self.assertFalse(learning.config_for(self.project)['automation']['ab_before_apply'])

    def test_inferred_draft_cannot_broaden_its_applicability_condition(self):
        from scripts.learning_experience import discover
        from scripts.learning_reflection import POLICY
        from scripts.runtime import model_consent

        inventory = learning.source_inventory(self.config)
        self.capture('case-a', 'first', inventory)
        self.capture('case-b', 'second', inventory)
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            scope = 'the task uses reportctl for a JSON report and permits verification'
            payload = {'rule': 'Run the reportctl verifier before returning the report.',
                       'applies_when': scope, 'source_ids': json.loads(queued['row_ids'])}

            def configured_model(prompt, attempt, model, **options):
                attempt.mkdir(parents=True)
                write_json(attempt / 'request.json', {'prompt': prompt, 'harness': 'codex'})
                write_json(attempt / 'run.json', {'status': 'completed'})
                result = payload.copy()
                if attempt.name == 'reflector':
                    self.assertIn('retain the hypothesis applicability condition verbatim', prompt)
                    result.update(decision='draft', reason='Both repaired reports matched the source.',
                                  matches=['report-rows'], name='', skill_md='',
                                  applies_when='verification is permitted',
                                  old_text='Write all rows to the report.',
                                  new_text='Write all rows to the report. When verification is permitted, run reportctl verify.')
                write_json(attempt / 'response.txt', result)
                return {'status': 'completed'}

            self.defer_scheduled_batch(db)
            with patch('scripts.runtime.run_model', side_effect=configured_model):
                ids = json.loads(queued['row_ids'])
                rows = db.execute('SELECT * FROM observations WHERE id IN (?,?,?,?) ORDER BY id', ids).fetchall()
                slot = sha256(f'{POLICY}:{queued["topic"]}'.encode()).hexdigest()[:20]
                with model_consent(lambda: None):
                    saved, stop = discover(self.config, db, rows, queued['witness'], 1, 1, slot)
                self.assertIsNone(stop)
                self.assertEqual(scope, saved['applies_when'])
                db.commit()
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            result = report['items'][0]['result']
            self.assertEqual('needs_review', result['status'], result)
            stored = json.loads(db.execute("SELECT lesson FROM learning_lessons "
                                           "WHERE json_extract(lesson, '$.experience_hypothesis')=1").fetchone()[0])
            self.assertEqual('verification is permitted', stored['applies_when'])
            self.assertEqual('The proposed edit omits the verified hypothesis applicability condition', stored['reason'])
            self.assertIsNone(stored['candidate_id'])
        self.assertEqual(self.original, (self.skill / 'SKILL.md').read_text())

    def test_resumed_legacy_discovery_releases_a_preflight_reservation(self):
        self.check_resumed_legacy_discovery_preflight(started=False)

    def test_resumed_legacy_discovery_keeps_a_reservation_after_a_started_retry(self):
        self.check_resumed_legacy_discovery_preflight(started=True)

    def test_resumed_legacy_discovery_waits_once_then_can_use_combined_reflection(self):
        self.check_resumed_legacy_discovery_preflight(started=False, error_code='service_unavailable')

    def check_resumed_legacy_discovery_preflight(self, *, started, error_code='authorization_required'):
        from scripts.learning_after_turn import status
        from scripts.learning_experience import discover
        from scripts.learning_reflection import POLICY
        from scripts.runtime import model_consent

        inventory = learning.source_inventory(self.config)
        self.capture('case-a', 'first', inventory)
        self.capture('case-b', 'second', inventory)
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            ids = json.loads(queued['row_ids'])
            rows = db.execute('SELECT * FROM observations WHERE id IN (?,?,?,?) ORDER BY id', ids).fetchall()
            slot = sha256(f'{POLICY}:{queued["topic"]}'.encode()).hexdigest()[:20]
            old_batch = 900
            db.execute("UPDATE after_turn_queue SET attempt_batch_id=? WHERE id=?", (old_batch, queued['id']))
            self.defer_scheduled_batch(db)

            def interrupted_preflight(prompt, attempt, model, **kwargs):
                if started:
                    prior = attempt.with_name(attempt.name + '.retry-1')
                    prior.mkdir(parents=True)
                    write_json(prior / 'run.json', {'status': 'provider_error', 'error': '503'})
                attempt.mkdir(parents=True)
                write_json(attempt / 'request.json', {'prompt': prompt, 'harness': 'codex'})
                write_json(attempt / 'run.json', {
                    'status': 'preflight_error', 'error_code': error_code, 'error': 'private fixture',
                })
                raise KeyboardInterrupt

            with (patch('scripts.runtime.run_model', side_effect=interrupted_preflight),
                  model_consent(lambda: None), self.assertRaises(KeyboardInterrupt)):
                discover(self.config, db, rows, queued['witness'], old_batch, old_batch, slot)
            self.assertEqual(1, status(db)['attempts_24h'])

            with patch('scripts.runtime.run_model') as model:
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            model.assert_not_called()
            if started:
                self.assertEqual('blocked', report['status'], report['items'])
                self.assertEqual(1, status(db)['attempts_24h'])
                self.assertEqual('done', self.queued(db)[0]['status'])
                with patch('scripts.runtime.run_model') as model:
                    self.assertEqual('no_evidence', run_batch(
                        self.config, db, after_turn_id=queued['id'], update=self.fail)['status'])
                model.assert_not_called()
                return
            self.assertEqual(error_code, report['status'], report['items'])
            self.assertNotIn('private fixture', json.dumps(report))
            self.assertEqual(0, status(db)['attempts_24h'])
            self.assertEqual('pending', self.queued(db)[0]['status'])
            self.assertIsNone(self.queued(db)[0]['attempt_batch_id'])

            with patch('scripts.runtime.run_model', return_value={'status': 'transport_error'}) as model:
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            model.assert_called_once()
            self.assertEqual('reflector', model.call_args.args[1].name)
            self.assertEqual('blocked', report['status'])
            self.assertEqual('done', self.queued(db)[0]['status'])
            self.assertEqual(1, status(db)['attempts_24h'])

    def test_service_wait_after_legacy_discovery_reuses_its_completed_result(self):
        self.check_service_wait_after_legacy_discovery(interrupted=False)

    def test_interrupted_service_wait_after_legacy_discovery_refunds_only_reflector(self):
        self.check_service_wait_after_legacy_discovery(interrupted=True)

    def check_service_wait_after_legacy_discovery(self, *, interrupted):
        from scripts.learning_after_turn import status
        from scripts.learning_experience import discover
        from scripts.learning_reflection import POLICY
        from scripts.runtime import model_consent

        inventory = learning.source_inventory(self.config)
        self.capture('case-a', 'first', inventory)
        self.capture('case-b', 'second', inventory)
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            ids = json.loads(queued['row_ids'])
            rows = db.execute('SELECT * FROM observations WHERE id IN (?,?,?,?) ORDER BY id', ids).fetchall()
            slot = sha256(f'{POLICY}:{queued["topic"]}'.encode()).hexdigest()[:20]
            old_batch = 900
            db.execute("UPDATE after_turn_queue SET attempt_batch_id=? WHERE id=?", (old_batch, queued['id']))
            self.defer_scheduled_batch(db)

            def initial_model(prompt, attempt, model, **kwargs):
                if attempt.name == 'experience':
                    attempt.mkdir(parents=True)
                    write_json(attempt / 'request.json', {'prompt': prompt, 'harness': 'codex'})
                    write_json(attempt / 'response.txt', {
                        'rule': 'Verify the saved report with the input table.',
                        'applies_when': 'the report comes from an approved source table',
                        'source_ids': ids,
                    })
                    result = {'status': 'completed', 'session_id': 'synthetic'}
                else:
                    from scripts.learning_dispatch import start_preparation

                    result = {'status': 'preflight_error', 'error_code': 'service_unavailable', 'run_id': 'c' * 32}
                    start_preparation(attempt, result['run_id'])
                write_json(attempt / 'run.json', result)
                if interrupted and result['status'] == 'preflight_error':
                    raise KeyboardInterrupt
                return result

            with patch('scripts.runtime.run_model', side_effect=initial_model) as model:
                with model_consent(lambda: None):
                    saved, stop = discover(self.config, db, rows, queued['witness'], old_batch, old_batch, slot)
                self.assertIsNone(stop)
                self.assertEqual(ids, saved['source_ids'])
                if interrupted:
                    with self.assertRaises(KeyboardInterrupt):
                        run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
                    self.assertEqual(2, status(db)['attempts_24h'])
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            self.assertEqual(['experience', 'reflector'], [call.args[1].name for call in model.call_args_list])
            self.assertEqual('service_unavailable', report['status'], report['items'])
            self.assertEqual(1, status(db)['attempts_24h'])
            self.assertEqual('pending', self.queued(db)[0]['status'])

            with patch('scripts.runtime.run_model', return_value={'status': 'transport_error'}) as model:
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            model.assert_called_once()
            self.assertEqual('reflector', model.call_args.args[1].name)
            self.assertEqual('blocked', report['status'])
            self.assertEqual(2, status(db)['attempts_24h'])

    def test_one_call_rejects_duplicate_source_ids_in_a_proposal(self):
        inventory = learning.source_inventory(self.config)
        self.capture('case-a', 'first', inventory)
        self.capture('case-b', 'second', inventory)
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            ids = json.loads(queued['row_ids'])

            def configured_model(_prompt, attempt, _model, **_options):
                attempt.mkdir(parents=True)
                write_json(attempt / 'response.txt', {
                    'rule': 'Verify the saved report with the input table.',
                    'applies_when': 'the report comes from an approved source table',
                    'source_ids': [*ids, ids[0]], 'decision': 'draft', 'reason': 'Both reports were repaired.',
                    'matches': ['report-rows'], 'name': '', 'skill_md': '', 'old_text': '', 'new_text': '',
                })
                return {'status': 'completed'}

            self.defer_scheduled_batch(db)
            with patch('scripts.runtime.run_model', side_effect=configured_model) as model:
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            model.assert_called_once()
            result = report['items'][0]['result']
            self.assertEqual('needs_review', result['status'])
            stored = db.execute('SELECT lesson, candidate_id FROM learning_lessons').fetchone()
            lesson = json.loads(stored['lesson'])
            self.assertEqual('The change must cite only complete verified episodes once', lesson['reason'])
            self.assertEqual([], lesson['sources'])
            self.assertEqual([], lesson['verified_repairs'])
            self.assertIsNone(stored['candidate_id'])

    def test_one_call_checks_the_decoded_skill_description_against_holdout(self):
        protected = 'Use the yellow auditor to check row parity.'
        self.cases['holdout']['prompt'] = protected
        skill_file = self.skill / 'SKILL.md'
        encoded = 'x' * 335 + ' ' + protected.replace(' ', r'\u0020')
        skill_file.write_text(self.original.replace('Report rows from a supplied JSON table.', f'"{encoded}"'))
        self.enable_native_inspections(distinct_outputs=True)
        inventory = learning.source_inventory(self.config)
        self.capture('case-a', 'first', inventory)
        self.capture('case-b', 'second', inventory)
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            self.defer_scheduled_batch(db)
            with patch('scripts.runtime.run_model') as model:
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            model.assert_not_called()
            self.assertEqual('needs_review', report['items'][0]['result']['status'])

    def test_scoped_draft_requires_existing_skill(self):
        proposal = {'old_text': '', 'new_text': ''}
        scope = 'the report comes from an approved source table'
        lesson = {'applies_when': scope, 'rule': 'Verify the saved report.'}
        with self.assertRaisesRegex(ValueError, 'needs its existing skill'):
            _draft(self.config, 'report-rows', None, proposal,
                   'lesson-test-scope', lesson, [], hypothesis_scope=scope)
        self.assertEqual(self.original, (self.skill / 'SKILL.md').read_text())

    def approve_experience(self, *, ab=True):
        policy = json.loads((self.project / learning.CONFIG).read_bytes())
        policy['automation']['ab_before_apply'] = ab
        write_json(self.project / learning.CONFIG, policy)
        holdout = self.project / 'evals/holdout.json'
        document = json.loads(holdout.read_bytes())
        document['experience_auto_apply'] = True
        write_json(holdout, document)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)

    def test_holdout_grant_does_not_override_disabled_background_ab(self):
        from scripts.learning_experience_publish import allowed

        self.approve_experience(ab=False)
        self.assertFalse(allowed(self.config, 'report-rows', 'report-rows', kind='new'))
        self.assertFalse(allowed(self.config, 'report-rows', 'report-rows', kind='update'))

    def test_unbound_experience_reaches_behavior_checks_only_under_current_topic_approval(self):
        from scripts.learning_experience_publish import allowed
        from scripts.learning_reflection import plan

        # A new skill starts with no native skill binding in either task.
        shutil.rmtree(self.skill)
        self.cases['holdout']['files'].pop()
        write_json(self.project / 'evals/holdout.json', {'evals': [self.cases['holdout']]})
        self.approve_experience()
        self.assertTrue(allowed(self.config, 'report-rows', 'report-rows', kind='new'))
        self.assertFalse(allowed(self.config, 'report-rows', 'other-skill', kind='new'))
        self.capture('case-a', 'first', [])
        self.capture('case-b', 'second', [])
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            ids = json.loads(queued['row_ids'])

            def infer(_prompt, attempt, _model, **_options):
                # This writer derives the description from the approved condition.
                self.assertNotIn('description', _options['output_schema']['properties'])
                attempt.mkdir(parents=True)
                write_json(attempt / 'response.txt', {
                    'rule': 'Verify the saved report with the input table.',
                    'applies_when': 'the report comes from an approved source table',
                    'source_ids': ids, 'decision': 'draft', 'reason': 'Both reports were repaired.',
                    'name': 'report-rows', 'skill_md': '', 'old_text': '', 'new_text': '',
                })
                return {'status': 'completed'}

            self.defer_scheduled_batch(db)
            with (patch('scripts.runtime.run_model', side_effect=infer),
                  patch('scripts.learning_batch.create_candidate', return_value={'status': 'blocked',
                         'reason': 'candidate_has_no_reproducible_deterministic_gain'}) as verify):
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            status = report['items'][0]['result']
            self.assertEqual('blocked', status['status'])
            self.assertEqual('candidate_has_no_reproducible_deterministic_gain', status['candidate'].get('reason'), status)
            verify.assert_called_once()
            candidate_id = status['candidate']['candidate_id']
            verification, = [item for item in plan(db, self.config, []) if item['operation'] == 'reflect-verify']
            self.assertEqual(ids, [item['id'] for item in verification['rows']])
            self.assertEqual('no_evidence', run_batch(
                self.config, db, after_turn_id=queued['id'], update=self.fail)['status'])
            self.assertFalse(self.skill.exists())
            with self.assertRaisesRegex(ValueError, 'independent behavior check'):
                apply_candidate(candidate_id=candidate_id, state_dir=self.config['state'], project_root=self.project)
            holdout = self.project / 'evals/holdout.json'
            holdout.write_bytes(holdout.read_bytes() + b'\n')
            self.assertFalse(allowed(self.config, 'report-rows', 'report-rows', kind='new'))
            self.assertFalse(any(item['operation'] == 'reflect-verify' for item in plan(db, self.config, [])))
        self.assertTrue(self.config['automation']['ab_before_apply'])

    def interrupt_experience_rename(self, name='new-report'):
        from scripts import learning_candidates

        self.approve_experience()
        lesson = {'experience_hypothesis': True, 'topic': name}
        content = self.project / name
        content.mkdir()
        (content / 'SKILL.md').write_text(self.original.replace('name: report-rows', f'name: {name}'))
        candidate = stage_candidate(content_path=content, state_dir=self.config['state'],
                                    project_root=self.project, name=name, kind='new', lesson=lesson)
        candidate_id = candidate['id']
        state = self.config['state']
        work = state / 'batches' / '1' / name / 'verification-test'
        work.mkdir(parents=True)
        report = work / 'benchmark.json'
        write_json(report, {})
        record_path = state / 'candidates' / candidate_id / 'candidate.json'
        record = json.loads(record_path.read_bytes())
        record['verification'] = {
            'workspace': str(work), 'report': str(report), 'report_hash': sha256(report.read_bytes()).hexdigest(),
            'trusted_pass': True, 'candidate_hash': record['candidate_hash'], 'source_hash': None,
        }
        write_json(record_path, record)
        intent = {'experience_policy': self.config['fingerprint'], 'candidate_id': candidate_id,
                  'candidate_hash': record['candidate_hash']}
        write_json(work.parent / 'publication-intent.json', intent)
        target = Path(record['target_path'])
        rename = learning_candidates._rename_noreplace

        class WorkerStopped(BaseException):
            pass

        def stop_after_rename(staged, destination):
            rename(staged, destination)
            raise WorkerStopped

        with patch.object(learning_candidates, '_rename_noreplace', side_effect=stop_after_rename):
            with self.assertRaises(WorkerStopped):
                apply_candidate(candidate_id=candidate_id, state_dir=state, project_root=self.project,
                                experience_review=lambda _record: None, harness='codex', catalog_probe=self.fail)
        self.assertTrue(target.is_dir())
        return state, target, record_path

    def test_scheduler_keeps_the_first_experience_result_if_the_second_grant_read_fails(self):
        from scripts import learning_candidates, learning_scheduler as scheduler

        state, first, _ = self.interrupt_experience_rename()
        _, second, _ = self.interrupt_experience_rename('another-report')
        with learning.connection(self.config):
            pass
        marker = state / 'enabled'
        marker.unlink()
        record = scheduler.registry.scope(self.config)
        records = {scheduler.registry.key(record): record}
        read = learning.read_regular
        rollback = learning_candidates.rollback_candidate
        restored = []

        def finish(**kwargs):
            result = rollback(**kwargs)
            restored.append(result['id'])
            return result

        def unavailable(path, *args, **kwargs):
            if restored and path == marker:
                raise OSError(5, 'temporary read failure')
            return read(path, *args, **kwargs)

        with (patch.object(learning_candidates, 'rollback_candidate', finish),
              patch.object(learning, 'read_regular', unavailable)):
            report, = scheduler._tick(records, dry_run=False)
        self.assertEqual(1, len(restored))
        self.assertEqual(1, sum(target.exists() for target in (first, second)))
        self.assertEqual('publication_rolled_back', report['reason'])
        self.assertEqual('publication_rolled_back', scheduler._tick(records, dry_run=False)[0]['reason'])
        self.assertFalse(first.exists() or second.exists())
        self.assertEqual('policy_unavailable_or_disabled', scheduler._tick(records, dry_run=False)[0]['reason'])
        self.wake.assert_not_called()

    def test_revocation_rolls_back_a_new_experience_skill_after_interrupted_rename(self):
        from scripts.learning_experience_publish import recover_interrupted

        state, target, record_path = self.interrupt_experience_rename()
        nested = self.project / 'reports' / 'daily'
        nested.mkdir(parents=True)
        (self.project / learning.CONFIG).write_text('{invalid json')
        with self.assertRaises(ValueError):
            learning.observe(nested, 'codex', 'test-session', 'test-turn', 'assistant', '', [])
        self.wake.assert_called_once_with({'root': self.project, 'state': state})
        self.wake.reset_mock()
        with redirect_stdout(io.StringIO()), patch('sys.stderr', new_callable=io.StringIO):
            self.assertNotEqual(learning.main(['inventory', str(nested)]), 0)
        self.wake.assert_called_once_with({'root': self.project, 'state': state})
        with redirect_stdout(io.StringIO()), patch('sys.stderr', new_callable=io.StringIO):
            self.assertNotEqual(learning.main(['work', str(nested)]), 0)
        self.assertFalse(target.exists())
        self.assertEqual('rolled_back', json.loads(record_path.read_bytes())['status'])
        self.assertEqual([], recover_interrupted({'root': self.project, 'state': state}, approved=False))

    def test_recovery_rolls_back_after_policy_removal_exposes_home_policy(self):
        _, target, record_path = self.interrupt_experience_rename()
        write_json(self.home / learning.CONFIG, {
            'schema_version': 1, 'enabled': True, 'scope': 'home', 'selection': 'all',
        })
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.home)]), 0)
        nested = self.project / 'reports'
        nested.mkdir()
        (self.project / learning.CONFIG).unlink()
        self.assertEqual(self.home, learning.config_for(nested)['root'])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['work', str(nested)]), 0)
        self.assertFalse(target.exists())
        self.assertEqual('rolled_back', json.loads(record_path.read_bytes())['status'])

    def test_recovery_searches_past_a_nearer_disabled_policy(self):
        state, target, record_path = self.interrupt_experience_rename()
        write_json(self.project / learning.CONFIG, {'schema_version': 1, 'enabled': False})
        child = self.project / 'child'
        write_json(child / learning.CONFIG, {'schema_version': 1, 'enabled': False})
        nested = child / 'reports'
        nested.mkdir()
        self.assertIsNone(learning.config_for(nested))
        with redirect_stdout(io.StringIO()), patch('sys.stderr', new_callable=io.StringIO):
            self.assertNotEqual(learning.main(['inventory', str(nested)]), 0)
        self.wake.assert_called_once_with({'root': self.project, 'state': state})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['work', str(nested)]), 0)
        self.assertFalse(target.exists())
        self.assertEqual('rolled_back', json.loads(record_path.read_bytes())['status'])

    def test_child_worker_does_not_use_its_lock_for_parent_recovery(self):
        from scripts.learning_defaults import enroll_native_scope
        from scripts.learning_worker import recover_revoked_scope

        _, target, _ = self.interrupt_experience_rename()
        (self.project / learning.CONFIG).unlink()
        workspace = self.project / 'managed'
        workspace.mkdir()
        (workspace / '.git').mkdir()
        enroll_native_scope(workspace, 'codex')
        config = learning.config_for(workspace)
        with (config['state'] / 'worker.lock').open('a') as lock:
            self.assertEqual([], recover_revoked_scope(workspace, lock.fileno(), current_root=config['root']))
        self.assertTrue(target.exists())

    def test_experience_revision_uses_the_opted_in_topic_holdout(self):
        self.approve_experience()
        settings = self.config['skills']['report-rows']
        settings.update(train='evals/other-train.json', holdout='evals/other-holdout.json')
        record = {'source_path': str(self.skill), 'lesson': {'experience_hypothesis': True}}
        approved, fixture_root = approved_cases(self.config, 'report-rows', record)
        self.assertEqual('evals/holdout.json', approved['holdout']['path'])
        self.assertEqual(self.project, fixture_root)

    def test_owner_resolution_applies_only_to_the_exact_conflict_and_only_for_experience(self):
        from scripts.learning_reflection import SCHEMA, _persist, _publication_conflict

        conflict = {'topic': 'report-rows', 'targets': [], 'contradiction': True, 'rule': 'Drop duplicates.'}
        lesson = {'topic': 'report-rows', 'name': 'report-rows'}
        with learning.connection(self.config) as db:
            db.execute(SCHEMA)
            _persist(db, 'exact-conflict', 'report-rows', [], conflict)
            raw = db.execute("SELECT lesson FROM learning_lessons WHERE id='exact-conflict'").fetchone()[0]
            self.assertIsNotNone(_publication_conflict(db, self.config, lesson, experience=True))
        holdout = self.project / 'evals/holdout.json'
        data = json.loads(holdout.read_bytes())
        data['experience_resolved_conflicts'] = {sha256(raw.encode()).hexdigest(): 'Preserve both occurrences.'}
        write_json(holdout, data)
        self.approve_experience()
        with learning.connection(self.config) as db:
            self.assertIsNone(_publication_conflict(db, self.config, lesson, experience=True))
            self.assertIsNotNone(_publication_conflict(db, self.config, lesson))
            _persist(db, 'other-conflict', 'report-rows', [], {**conflict, 'rule': 'Ignore matching rows.'})
            self.assertIsNotNone(_publication_conflict(db, self.config, lesson, experience=True))

    def test_scoped_draft_preserves_crlf_and_requires_body_edit_access(self):
        from scripts.utils import tree_hash

        original = self.original.replace('\n', '\r\n').encode() + 'Keep this comment: café.\r\n'.encode()
        (self.skill / 'SKILL.md').write_bytes(original)
        config = learning.config_for(self.project)
        scope = 'the report comes from an approved source table'
        lesson = {'applies_when': scope, 'rule': 'Verify that the delimiter is `a  b`.', 'experience_hypothesis': True}
        proposal = {'old_text': '', 'new_text': ''}
        target = self.skill, tree_hash(self.skill)
        config['skills']['report-rows']['editable'] = ['scripts/*']
        with self.assertRaisesRegex(ValueError, 'unapproved path: SKILL.md'):
            _draft(config, 'report-rows', target, proposal, 'lesson-read-only-body', lesson, [], hypothesis_scope=scope)
        config['skills']['report-rows']['editable'] = ['SKILL.md']
        cid = 'lesson-verbatim-body'
        _draft(config, 'report-rows', target, proposal, cid, lesson, [], hypothesis_scope=scope)
        candidate = (config['state'] / 'candidates' / cid / 'report-rows/SKILL.md').read_bytes()
        _, body = parse_frontmatter(original.decode(), required=True)
        self.assertTrue(candidate.endswith(body.encode()))
        self.assertNotIn(b'\n', candidate.replace(b'\r\n', b''))
        self.assertIn(b'`a  b`', candidate)
        self.assertEqual(original, (self.skill / 'SKILL.md').read_bytes())
        config['skills']['report-rows']['editable'] = ['scripts/*']
        with self.assertRaisesRegex(ValueError, 'unapproved path: SKILL.md'):
            _draft(config, 'report-rows', target, proposal, cid, lesson, [], hypothesis_scope=scope)

    def set_input_comparisons(self):
        train = self.project / 'evals/train.json'
        data = json.loads(train.read_text())
        for row in data['evals']:
            check = row['checks'][0]
            check.pop('value')
            check['type'] = 'json_multiset_matches_input'
            check['input'] = {'file': row['files'][0]['destination']}
            check['file'] = f"{row['id']}-report.json"
            self.cases[row['id']]['checks'][0]['file'] = check['file']
        write_json(train, data)

    def test_one_fixed_expectation_records_only_the_missing_check_without_a_model(self):
        from scripts.learning_reflection import plan

        inventory = learning.source_inventory(self.config)
        self.capture('case-a', 'first', inventory, repair_answer='FIXED_EXAMPLE_CANARY')
        self.capture('case-a', 'copy', inventory)
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            ids = json.loads(queued['row_ids'])
            self.assertEqual(len(ids), 2)
            self.defer_scheduled_batch(db)
            with (patch('scripts.runtime.run_model', side_effect=self.fail) as runner,
                  patch('scripts.learning_batch.create_candidate', side_effect=self.fail) as create):
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            runner.assert_not_called()
            create.assert_not_called()
            self.assertEqual('needs_review', report['items'][0]['result']['status'])
            row, = db.execute('SELECT lesson, candidate_id FROM learning_lessons')
            self.assertIsNone(row['candidate_id'])
            self.assertNotIn('FIXED_EXAMPLE_CANARY', row['lesson'])
            self.assertNotIn('[1, 2, 3]', row['lesson'])
            lesson = json.loads(row['lesson'])
            self.assertTrue(lesson['experience_hypothesis'])
            self.assertEqual(ids, lesson['source_ids'])
            self.assertFalse(lesson.get('rule'))
            self.assertIn('independent input', lesson['next_check'])
            self.assertEqual('json_multiset_equals', lesson['verified_repair_check']['type'])
            self.assertEqual([], [item for item in plan(db, self.config, []) if item['operation'] == 'reflect-verify'])
        self.capture('case-b', 'second', inventory)
        with learning.connection(self.config) as db:
            done, queued = self.queued(db)
            self.assertEqual('done', done['status'])
            self.assertEqual(4, len(json.loads(queued['row_ids'])))

    def test_one_checked_repair_stays_private_and_does_not_block_repeated_evidence(self):
        from scripts.learning_reflection import plan

        self.set_input_comparisons()
        self.approve_experience()
        inventory = learning.source_inventory(self.config)
        self.capture('case-a', 'first', inventory)
        self.capture('case-a', 'duplicate', inventory)

        def response(attempt, ids, check):
            attempt.mkdir(parents=True)
            write_json(attempt / 'response.txt', {
                'rule': check['rule'], 'applies_when': check['applies_when'], 'source_ids': ids,
                'decision': 'draft', 'reason': 'A pre-delivery check could catch these missing rows.',
                'matches': ['report-rows'], 'name': '', 'skill_md': '', 'old_text': '', 'new_text': '',
            })
            return {'status': 'completed'}

        def single_model(prompt, attempt, _model, **options):
            self.assertTrue(options['text_only'])
            self.assertNotIn('reported_action', prompt)
            material = json.JSONDecoder().raw_decode(prompt.split('\n', 1)[1])[0]
            self.assertEqual({'failure_id': single_ids[0], 'repair_id': single_ids[1]}, material['verified_repair'])
            return response(attempt, single_ids, material['verified_repair_check'])

        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            single_ids = json.loads(queued['row_ids'])
            self.assertEqual(2, len(single_ids))
            self.defer_scheduled_batch(db)
            with (patch('scripts.runtime.run_model', side_effect=single_model) as model,
                  patch('scripts.learning_batch.create_candidate') as verify):
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
                model.assert_called_once()
                verify.assert_not_called()
            self.assertEqual('needs_review', report['items'][0]['result']['status'])
            row = db.execute('SELECT lesson, candidate_id FROM learning_lessons').fetchone()
            self.assertIsNone(row['candidate_id'])
            single_lesson = json.loads(row['lesson'])
            self.assertEqual(single_ids, single_lesson['source_ids'])
            self.assertEqual('json_multiset_matches_input', single_lesson['verified_repair_check']['type'])
            self.assertRegex(single_lesson['verified_repair_check']['sha256'], r'^[0-9a-f]{64}$')
            self.assertIn('duplicate counts', single_lesson['rule'])
            self.assertIn('Independent behavior evidence', single_lesson['reason'])
            self.assertEqual([], [item for item in plan(db, self.config, []) if item['operation'] == 'reflect-verify'])

        self.capture('case-b', 'second', inventory)
        with learning.connection(self.config) as db:
            done, queued = self.queued(db)
            self.assertEqual('done', done['status'])
            both_pairs = json.loads(queued['row_ids'])
            self.assertEqual(4, len(both_pairs))
            with patch('scripts.runtime.run_model', side_effect=lambda prompt, attempt, model, **options:
                       response(attempt, both_pairs[:-1], single_lesson)):
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            self.assertEqual('needs_review', report['items'][0]['result']['status'])
            rejected = json.loads(db.execute('SELECT lesson FROM learning_lessons ORDER BY rowid DESC LIMIT 1')
                                  .fetchone()[0])
            self.assertIn('two independent inputs', rejected['reason'])

        self.capture('case-c', 'third', inventory)
        with learning.connection(self.config) as db:
            _, _, queued = self.queued(db)
            repeated_ids = json.loads(queued['row_ids'])
            self.assertEqual(6, len(repeated_ids))

            def repeated_model(prompt, attempt, _model, **_options):
                self.assertIn('Cite complete episodes from at least two independent input groups.', prompt)
                self.assertNotIn('verified_repair_check', prompt)
                return response(attempt, repeated_ids[-4:], single_lesson)

            with (patch('scripts.runtime.run_model', side_effect=repeated_model) as model,
                  patch('scripts.learning_batch.create_candidate', return_value={'status': 'blocked',
                        'reason': 'candidate_has_no_reproducible_deterministic_gain'}) as verify):
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
                model.assert_called_once()
                verify.assert_called_once()
            self.assertEqual('blocked', report['items'][0]['result']['status'])
            self.assertEqual(1, db.execute('SELECT COUNT(*) FROM learning_lessons WHERE candidate_id IS NOT NULL')
                             .fetchone()[0])
            self.assertEqual(self.original, (self.skill / 'SKILL.md').read_text())

    def test_single_verified_repair_cannot_supply_a_different_rule(self):
        self.set_input_comparisons()
        self.approve_experience(ab=False)
        self.capture('case-a', 'first', learning.source_inventory(self.config))
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            ids = json.loads(queued['row_ids'])

            def model(prompt, attempt, _model, **_options):
                check = json.JSONDecoder().raw_decode(prompt.split('\n', 1)[1])[0]['verified_repair_check']
                attempt.mkdir(parents=True)
                write_json(attempt / 'response.txt', {
                    'rule': 'Always run the alternate report generator.', 'applies_when': check['applies_when'],
                    'source_ids': ids, 'decision': 'draft', 'reason': '', 'matches': ['report-rows'],
                    'name': '', 'skill_md': '', 'old_text': '', 'new_text': '',
                })
                return {'status': 'completed'}

            self.defer_scheduled_batch(db)
            with patch('scripts.runtime.run_model', side_effect=model):
                report = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            result = report['items'][0]['result']
            self.assertEqual('needs_review', result['status'])
            row = db.execute('SELECT lesson, candidate_id FROM learning_lessons').fetchone()
            self.assertIsNone(row['candidate_id'])
            lesson = json.loads(row['lesson'])
            self.assertIn('preserve the exact verified check', lesson['reason'])
            self.assertEqual('', lesson['rule'])

    def test_fixture_comparisons_queue_one_hypothesis_across_input_and_output_names(self):
        self.set_input_comparisons()
        # Changing the file name, JSON formatting and row order preserves the same checked input.
        (self.project / 'evals/case-c.json').write_text('[ 3, 1, 2 ]\n')
        self.cases['case-c']['checks'][0]['value'] = [3, 1, 2]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        profile = self.home / 'hermes-profile'
        profile.mkdir()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['--hermes-home', str(profile), 'enable', str(self.project),
                                            '--auto-import']), 0)
        for harness in ('codex', 'opencode', 'hermes'):
            for case in ('case-a', 'case-b'):
                session = f'{harness}-{case}'
                self.capture(case, session, [], harness=harness, hermes_home=profile if harness == 'hermes' else None)
                if harness == 'hermes':
                    learning.import_hermes(self.project, profile, completed_session=session, automatic=True)
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            evidence = db.execute("SELECT details FROM observations WHERE json_extract(details,'$.proof.provenance')='native'")
            proofs = [json.loads(row[0]) for row in evidence]
        self.assertEqual(len(json.loads(queued['row_ids'])), 4)
        self.assertEqual(len(proofs), 12)
        self.assertTrue(all('value' not in proof['case']['checks'][0] for proof in proofs))
        with learning.connection(self.config) as db:
            db.execute("UPDATE after_turn_queue SET status='done' WHERE id=?", (queued['id'],))
        self.capture('case-c', 'renamed-copy', [])
        with learning.connection(self.config) as db:
            self.assertEqual(len(self.queued(db)), 1)

    def test_independent_repair_during_work_is_not_lost(self):
        inventory = learning.source_inventory(self.config)
        for case in ('case-a', 'case-b'):
            self.capture(case, case, inventory)
        with learning.connection(self.config) as db:
            first, = self.queued(db)
            db.execute("UPDATE after_turn_queue SET status='running',attempt_batch_id=1 WHERE id=?", (first['id'],))
        self.capture('case-c', 'new-chat', inventory)
        self.capture('case-c', 'same-input', inventory)
        with learning.connection(self.config) as db:
            active, successor = self.queued(db)
            self.assertEqual(first['witness'], active['witness'])
            self.assertNotEqual(first['witness'], successor['witness'])
            self.assertEqual('pending', successor['status'])

    def test_a_later_independent_repair_can_start_a_new_cohort(self):
        inventory = learning.source_inventory(self.config)
        for case in ('case-a', 'case-b'):
            self.capture(case, case, inventory)
        with learning.connection(self.config) as db:
            first, = self.queued(db)
            db.execute("UPDATE after_turn_queue SET status='done' WHERE id=?", (first['id'],))
        self.capture('case-b', 'another-chat-same-input', inventory)
        with learning.connection(self.config) as db:
            self.assertEqual(1, len(self.queued(db)))
        self.capture('case-c', 'another-independent-task', inventory)
        with learning.connection(self.config) as db:
            self.assertEqual(2, len(self.queued(db)))

    def test_discovery_blocks_protected_material_in_case_text_before_any_model_call(self):
        train = self.project / 'evals/train.json'
        data = json.loads(train.read_text())
        data['evals'][0]['expectations'].append(self.cases['holdout']['prompt'])
        write_json(train, data)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        inventory = learning.source_inventory(self.config)
        for case in ('case-a', 'case-b'):
            self.capture(case, case, inventory, prompt=f'[skillcraft-case:{case}]')
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            self.defer_scheduled_batch(db)
            with patch('scripts.runtime.run_model') as model:
                result = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            model.assert_not_called()
            self.assertEqual('needs_review', result['items'][0]['result']['status'])

    def test_holdout_copy_under_another_case_id_never_queues_discovery(self):
        train = self.project / 'evals/train.json'
        data = json.loads(train.read_text())
        private = self.skill / 'references/holdout-fixture.txt'
        copied = self.project / 'evals/ordinary-notes.txt'
        copied.write_bytes(private.read_bytes())
        data['evals'][0]['files'].append({'source': 'evals/ordinary-notes.txt', 'destination': 'notes.txt'})
        write_json(train, data)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        inventory = learning.source_inventory(self.config)
        self.capture('case-a', 'ordinary-a', inventory)
        with learning.connection(self.config) as db:
            self.assertEqual(self.queued(db), [])
        self.capture('case-b', 'ordinary-b', inventory)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='failure' AND case_id='case-a'")
                             .fetchone()[0], 1)
            self.assert_only_fixed_check(db, 'case-b')

    def test_queued_cohort_is_rechecked_when_its_input_becomes_holdout(self):
        inventory = learning.source_inventory(self.config)
        for case in ('case-a', 'case-b'):
            self.capture(case, case, inventory)
        holdout = self.project / 'evals/holdout.json'
        data = json.loads(holdout.read_text())
        copied = self.project / 'evals/protected-input.json'
        copied.write_bytes((self.project / 'evals/case-a.json').read_bytes())
        data['evals'][0]['files'].append('evals/protected-input.json')
        write_json(holdout, data)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            self.defer_scheduled_batch(db)
            with patch('scripts.runtime.run_model') as model:
                result = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            model.assert_not_called()
            self.assertEqual('needs_review', result['items'][0]['result']['status'])

    def test_training_fixture_drift_stops_already_queued_discovery(self):
        inventory = learning.source_inventory(self.config)
        for case in ('case-a', 'case-b'):
            self.capture(case, case, inventory)
        write_json(self.project / 'evals/case-a.json', [20])
        with learning.connection(self.config) as db:
            queued, = self.queued(db)
            self.defer_scheduled_batch(db)
            with patch('scripts.runtime.run_model') as model:
                result = run_batch(self.config, db, after_turn_id=queued['id'], update=self.fail)
            model.assert_not_called()
            self.assertEqual('needs_review', result['items'][0]['result']['status'])
