import json
import sqlite3
import unittest

from scripts.learning_experience_evidence import episodes


class ExperienceEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            CREATE TABLE observations (
                id INTEGER PRIMARY KEY, witness TEXT, harness TEXT, session TEXT, turn TEXT,
                kind TEXT, topic TEXT, skill TEXT, version TEXT, details TEXT,
                case_id TEXT, independent TEXT);
        ''')
        self.config = {
            'fingerprint': 'c' * 64, 'automation': {'reflect': True},
            'automation_inputs': {'cases': {'reports': {'train': {'sha256': 'd' * 64}}}},
        }
        self.case = {
            'id': 'case-1', 'prompt': 'Build a report from the approved input.',
            'expectations': ['Include the approved marker.'],
            'checks': [{'type': 'contains', 'text': 'Report contains owner marker.',
                        'file': 'report.txt', 'value': 'READY'}],
            'files': [{'source': '/fixture/input.md', 'destination': 'input.md', 'role': 'source'}],
        }
        self.fixture = {'input.md': 'e' * 64}
        self.artifact_fail = {'report.txt': 'a' * 64}
        self.artifact_pass = {'report.txt': 'b' * 64}
        self.counter = 0

    def add(self, kind, *, session='s1', turn=None, case=None, passed=None,
            event=None, artifacts=None, config_sha=None, provenance='native', skill='demo',
            version='v1', checks=None, input_rows=None, answer='Wrote the report and checked its contents.'):
        self.counter += 1
        turn = turn or f't{self.counter}'
        case = case or self.case
        if passed is None:
            passed = kind != 'failure'
        checks = checks or [{'text': 'Report contains owner marker.', 'passed': passed}]
        proof = {
            'provenance': provenance, 'skill': skill, 'version': version,
            'output_window': 'exclusive',
            'snapshot_bound': True,
            'case_id': case['id'], 'input_hash': ('f' if case['id'] == 'case-1' else '1') * 64,
            'dataset_sha256': 'd' * 64,
            'config_sha256': config_sha or 'c' * 64,
            'session_fixture_hashes': self.fixture,
            'artifacts': artifacts or (self.artifact_fail if kind == 'failure' else self.artifact_pass),
            'tool_event_hashes': [event or f'{self.counter:064x}'],
        }
        if input_rows is not None:
            proof['input_rows_sha256'] = input_rows
        details = {'proof': proof, 'case': case, 'checks': checks,
                   'answer': answer, 'prompt': case['prompt']}
        event_hash = proof['tool_event_hashes'][0]
        proof['artifact_write_event_hashes'] = [event_hash]
        witness = json.dumps(['codex', session, turn, event_hash, 'tool'])
        self.db.execute('INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,details,case_id,independent) '
                        'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                        (json.dumps(['codex', session, turn, str(self.counter), kind]), 'codex', session, turn,
                         kind, 'reports', skill, version, json.dumps(details), case['id'], 'independent'))
        evidence_id = self.db.execute('SELECT last_insert_rowid()').fetchone()[0]
        tool_details = json.dumps({'tool': 'terminal', 'status': 'error' if kind == 'failure' else 'ok',
                                   'completed': True})
        self.db.execute('INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,details,case_id,independent) '
                        'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                        (witness, 'codex', session, turn, 'tool', 'reports', skill, version,
                         tool_details, case['id'], 'independent'))
        return evidence_id

    def test_pairs_native_failed_check_with_later_fully_passing_changed_output(self):
        failure_id = self.add('failure', passed=False, artifacts=self.artifact_fail)
        repair_id = self.add('correction', passed=True, artifacts=self.artifact_pass)

        result = episodes(self.db, self.config)

        rows = result[('reports', 'demo', 'v1')]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['failure_id'], rows[0]['repair_id']), (failure_id, repair_id))
        self.assertEqual(len(rows[0]['family']), 64)
        self.assertEqual(rows[0]['summary']['reported_action_source'], 'assistant_final_answer_self_report')
        self.assertEqual(rows[0]['summary']['failure_actions'][0]['tool'], 'terminal')
        self.assertEqual(rows[0]['summary']['verified_checks'][0]['passed'], True)
        json.dumps(list(result.values()))

    def test_legacy_native_proofs_without_a_window_do_not_form_a_hypothesis(self):
        self.add('failure')
        self.add('correction')
        self.db.execute("UPDATE observations SET details=json_remove(details, '$.proof.output_window')")
        self.assertEqual(episodes(self.db, self.config), {})

    def test_separately_graded_receipts_cannot_form_an_automatic_hypothesis(self):
        self.add('failure')
        self.add('correction')
        self.db.execute("UPDATE observations SET details=json_remove(details, '$.proof.snapshot_bound')")
        self.assertEqual(episodes(self.db, self.config), {})

    def test_hermes_profiles_cannot_stitch_shared_session_ids_or_tool_calls(self):
        self.add('failure')
        self.add('correction')
        self.db.execute("UPDATE observations SET harness='hermes', witness=json_set(witness, '$[0]', 'hermes')")
        self.db.execute("UPDATE observations SET details=json_set(details, '$.hermes_profile', ?), "
                        "witness=json_insert(witness, '$[#]', ?) WHERE turn='t1'", ('a' * 64, 'a' * 64))
        self.db.execute("UPDATE observations SET details=json_set(details, '$.hermes_profile', ?), "
                        "witness=json_insert(witness, '$[#]', ?) WHERE turn='t2'", ('b' * 64, 'b' * 64))
        self.assertEqual(episodes(self.db, self.config), {})
        self.db.execute("UPDATE observations SET details=json_set(details, '$.hermes_profile', ?) WHERE kind='correction'",
                        ('a' * 64,))
        self.assertEqual(episodes(self.db, self.config), {})
        self.db.execute("UPDATE observations SET details=json_set(details, '$.hermes_profile', ?), "
                        "witness=json_set(witness, '$[5]', ?) WHERE turn='t2'", ('a' * 64, 'a' * 64))
        self.assertEqual(len(episodes(self.db, self.config)[('reports', 'demo', 'v1')]), 1)

    def test_skips_receipts_with_bytes_from_approved_skill_holdout(self):
        self.add('failure')
        self.add('correction')
        key = ('reports', 'demo', 'v1')
        self.assertIn(key, episodes(self.db, self.config))
        for digest in ('e' * 64, 'b' * 64, 'd' * 64):
            with self.subTest(digest=digest):
                self.config['approval'] = {'demo': {'fixtures': [{'split': 'holdout', 'sha256': digest}]}}
                self.assertEqual(episodes(self.db, self.config), {})
        self.config['approval'] = {'demo': {'datasets': {'holdout': {'sha256': 'e' * 64}}}}
        self.assertEqual(episodes(self.db, self.config), {})

    def test_rejects_non_native_unapproved_or_non_independent_pairs(self):
        self.add('failure', passed=False)
        self.add('correction', passed=True, provenance='manual')
        self.assertEqual(episodes(self.db, self.config), {})

        self.db.execute('DELETE FROM observations')
        self.counter = 0
        self.add('failure', passed=False, artifacts=self.artifact_fail)
        self.add('correction', passed=True, artifacts=self.artifact_pass, config_sha='f' * 64)
        self.assertEqual(episodes(self.db, self.config), {})

        self.db.execute('DELETE FROM observations')
        self.counter = 0
        self.add('failure', passed=False, artifacts=self.artifact_fail)
        self.add('correction', passed=True, artifacts=self.artifact_pass, event='0' * 64)
        self.db.execute("UPDATE observations SET details=json_set(details, '$.proof.tool_event_hashes[0]', ?) "
                        'WHERE kind=\'failure\'', ('0' * 64,))
        self.assertEqual(episodes(self.db, self.config), {})

    def test_distinct_case_aliases_same_verified_input_collapse_and_retries_do_not_inflate(self):
        self.add('failure', passed=False, artifacts=self.artifact_fail)
        self.add('correction', passed=True, artifacts=self.artifact_pass)
        alias = {**self.case, 'id': 'another-case-id'}
        # A distinct session with the same actual prompt, requirements, checks and fixture is not
        # an independent group, even though its case and proof input hashes differ.
        self.add('failure', session='s2', case=alias, passed=False, artifacts=self.artifact_fail)
        self.add('correction', session='s2', case=alias, passed=True, artifacts=self.artifact_pass)
        rows = episodes(self.db, self.config)[('reports', 'demo', 'v1')]
        self.assertEqual(len(rows), 1)

    def test_distinct_input_data_counts_and_wrong_exclusion_is_not_emitted(self):
        self.add('failure', passed=False, artifacts=self.artifact_fail)
        self.add('correction', passed=True, artifacts=self.artifact_pass)
        other = {**self.case, 'id': 'case-2', 'prompt': 'Build a report from the second input.'}
        # A distinct approved input byte sequence must count independently.
        self.fixture = {'input.md': '9' * 64}
        self.add('failure', session='s2', case=other, passed=False, artifacts=self.artifact_fail)
        self.add('correction', session='s2', case=other, passed=True, artifacts=self.artifact_pass)
        self.config['exclude'] = ['demo']
        self.assertEqual(episodes(self.db, self.config), {})
        self.config['exclude'] = []
        self.assertEqual(len(episodes(self.db, self.config)[('reports', 'demo', 'v1')]), 2)

    def test_passing_input_changes_do_not_make_the_same_failed_input_independent(self):
        primary = {'type': 'json_multiset_matches_input', 'text': 'Every primary row',
                   'file': 'report.json', 'path': ['primary'], 'input': {'file': 'primary.json'}}
        auxiliary = {'type': 'json_multiset_matches_input', 'text': 'Every auxiliary row',
                     'file': 'report.json', 'path': ['auxiliary'], 'input': {'file': 'auxiliary.json'}}
        files = [{'destination': name, 'role': 'source'} for name in ('primary.json', 'auxiliary.json')]
        failed = [{'text': primary['text'], 'passed': False}, {'text': auxiliary['text'], 'passed': True}]
        passed = [{'text': check['text'], 'passed': True} for check in (primary, auxiliary)]

        def capture(case_id, key, auxiliary_input):
            case = {**self.case, 'id': case_id, 'checks': [primary, auxiliary], 'files': files}
            self.fixture = {'primary.json': key, 'auxiliary.json': auxiliary_input}
            source = {'session': case_id, 'case': case, 'input_rows': [key, auxiliary_input]}
            return (self.add('failure', checks=failed, **source), self.add('correction', checks=passed, **source))

        first = capture('case-1', 'e' * 64, '8' * 64)
        capture('same-primary', 'e' * 64, '9' * 64)
        from scripts.learning_experience import _eligible

        self.assertEqual(list(_eligible(self.db, self.config)), [])
        third = capture('different-primary', '7' * 64, '9' * 64)

        repairs = episodes(self.db, self.config)[('reports', 'demo', 'v1')]
        self.assertEqual([(item['failure_id'], item['repair_id']) for item in repairs], [first, third])
        self.assertEqual(len(list(_eligible(self.db, self.config))), 1)

    def test_unbound_native_pair_is_kept_for_new_skill_creation(self):
        self.add('failure', passed=False, skill=None, version=None, artifacts=self.artifact_fail)
        self.add('correction', passed=True, skill=None, version=None, artifacts=self.artifact_pass)
        self.assertIn(('reports', None, None), episodes(self.db, self.config))

    def test_fixed_checks_preserve_evidence_without_inferring_a_rule_from_a_value(self):
        from scripts.learning_experience import _eligible

        self.config.update(skills={'demo': {}})
        self.config['automation']['improve'] = True
        for kind in ('equals', 'json_equals', 'json_multiset_equals', 'contains', 'exists'):
            with self.subTest(kind=kind):
                self.db.execute('DELETE FROM observations')
                check = {**self.case['checks'][0], 'type': kind, 'file': 'report.txt'}
                if kind != 'exists':
                    check['value'] = ['expected'] if kind == 'json_multiset_equals' else 'expected'
                else:
                    check.pop('value', None)
                case = {**self.case, 'checks': [check]}
                self.add('failure', passed=False, case=case, artifacts=self.artifact_fail)
                self.add('correction', passed=True, case=case, artifacts=self.artifact_pass)
                if kind in ('contains', 'exists'):
                    self.assertEqual([], list(_eligible(self.db, self.config)))
                    continue
                (_, _, cohort), = _eligible(self.db, self.config)
                receipt = cohort[0]['verified_repair_check']
                self.assertEqual({'type', 'sha256'}, set(receipt))
                self.assertEqual(kind, receipt['type'])

    def test_single_pair_requires_improve_permission_and_the_exact_checked_output(self):
        from scripts.learning_experience import _eligible, supports

        check = {'type': 'json_multiset_matches_input', 'text': 'Every source row',
                 'file': 'report.json', 'path': ['rows'], 'input': {'file': 'input.md'}}
        case = {**self.case, 'checks': [check]}
        before = self.add('failure', case=case, checks=[{'text': check['text'], 'passed': False}],
                          input_rows=['1' * 64], artifacts={'report.json': 'a' * 64, 'other.json': 'b' * 64})
        after = self.add('correction', case=case, checks=[{'text': check['text'], 'passed': True}],
                         input_rows=['1' * 64], artifacts={'report.json': 'c' * 64, 'other.json': 'd' * 64})
        self.config['skills'] = {'demo': {}}
        self.config['automation']['create'] = True
        self.assertEqual([], list(_eligible(self.db, self.config)))
        self.config['automation']['improve'] = True
        (_, _, cohort), = _eligible(self.db, self.config)
        repair, = cohort
        self.assertIn('`["rows"]`', repair['verified_repair_check']['applies_when'])
        self.assertFalse(supports(cohort, {before, after}))
        self.config['skills'] = {}
        self.assertEqual([], list(_eligible(self.db, self.config)))
        self.config['skills'] = {'demo': {}}
        self.db.execute('UPDATE observations SET details=json_set(details, ?, ?) WHERE id=?',
                        ('$.proof.artifacts."report.json"', 'a' * 64, after))
        self.assertEqual(1, len(episodes(self.db, self.config)[('reports', 'demo', 'v1')]))
        self.assertEqual([], list(_eligible(self.db, self.config)))

    def test_requires_failure_then_every_check_passes_and_outputs_change(self):
        self.add('correction', passed=False, artifacts=self.artifact_fail)
        self.add('success', passed=True, artifacts=self.artifact_pass)
        self.assertEqual(episodes(self.db, self.config), {})

        self.db.execute('DELETE FROM observations')
        self.counter = 0
        self.add('failure', passed=False, artifacts=self.artifact_fail)
        self.add('success', checks=[{'text': 'One check passed.', 'passed': True},
                                    {'text': 'Another check failed.', 'passed': False}],
                 artifacts=self.artifact_pass)
        self.assertEqual(episodes(self.db, self.config), {})

        self.db.execute('DELETE FROM observations')
        self.counter = 0
        self.add('failure', passed=False, artifacts=self.artifact_pass)
        self.add('success', passed=True, artifacts=self.artifact_pass)
        self.assertEqual(episodes(self.db, self.config), {})


if __name__ == '__main__':
    unittest.main()
