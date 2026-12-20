import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning
from scripts.learning_observations import derived_cases
from scripts.utils import write_json


class ArtifactEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.home / 'project'
        self.project.mkdir()
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.dict('os.environ', {learning.INTERNAL: '0'}))
        self.enterContext(patch.object(learning, 'wake'))
        self.skill = self.project / '.agents/skills/demo'
        self.skill.mkdir(parents=True)
        (self.skill / 'SKILL.md').write_text(
            '---\nname: demo\ndescription: A demo skill.\n---\nUse the supplied notes.\n')
        (self.project / 'evals').mkdir()
        (self.project / 'evals/notes.md').write_text('Approved fixture.\n')
        write_json(self.project / 'evals/train.json', {'evals': [{
            'id': 'case-a', 'prompt': 'Create a summary from notes.md.',
            'expectations': ['The summary matches the owner checks.'],
            'files': [{'source': 'evals/notes.md', 'destination': 'notes.md'}],
            'checks': [
                {'text': 'The summary includes the marker.', 'type': 'contains',
                 'file': 'summary.txt', 'value': 'APPROVED'},
                {'text': 'The metadata file exists.', 'type': 'exists', 'file': 'meta.json'},
            ],
        }]})
        write_json(self.project / 'evals/holdout.json', {'evals': [{
            'id': 'case-h', 'prompt': 'Create a private holdout.', 'checks': [
                {'text': 'Never used by session proof.', 'type': 'exists', 'file': 'private.txt'},
            ],
        }]})
        write_json(self.project / learning.CONFIG, {
            'schema_version': 1, 'enabled': True, 'selection': 'all',
            'automation': {'create': True, 'cases': {
                'demo-topic': {'train': 'evals/train.json', 'holdout': 'evals/holdout.json'},
            }},
        })
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        self.bindings = learning.binding(self.config, learning.source_inventory(self.config))

    def record_turn(self, *, status='error', prompt=None, session='s1', turn='t1', bound=True):
        prompt = prompt or 'Create a summary from notes.md.'
        learning.observe(self.project, 'codex', session, turn, 'user', prompt, [])
        outputs = self.project / 'outputs'
        if outputs.is_dir():
            for artifact in outputs.rglob('*'):
                if artifact.is_file() and not artifact.is_symlink():
                    metadata = artifact.stat()
                    os.utime(artifact, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000_000))
        learning.observe(self.project, 'codex', session, turn, 'assistant', 'The summary is ready.',
                         learning.source_inventory(self.config) if bound else [],
                         tool_events=[{'id': f'{session}-tool', 'tool': 'terminal', 'status': status}])

    def begin_artifact_turn(self, harness, session, turn, *, prompt='Create a summary from notes.md.', profile=None):
        learning.observe(self.project, harness, session, turn, 'user', prompt, [], hermes_home=profile)

    def complete_artifact_turn(self, harness, session, turn, *, tool='write', profile=None, observed=True):
        events = [{'id': f'{session}-{turn}', 'tool': tool, 'status': 'ok', 'completed': True}]
        learning.observe(self.project, harness, session, turn, 'assistant', 'Summary ready.', [],
                         hermes_home=profile, tool_events=events if observed else [])

    def write_summary(self, text='APPROVED'):
        outputs = self.project / 'outputs'
        outputs.mkdir(exist_ok=True)
        (outputs / 'summary.txt').write_text(text)
        write_json(outputs / 'meta.json', {'value': text})

    def test_multi_skill_task_can_pass_or_fail_without_individual_credit(self):
        from scripts.learning_journal import status

        sibling = self.skill.parent / 'other'
        sibling.mkdir()
        (sibling / 'SKILL.md').write_text('---\nname: other\ndescription: Check details.\n---\nVerify facts.\n')
        self.config = learning.config_for(self.project)
        for turn, marker in [('good', 'APPROVED'), ('bad', 'MISSING')]:
            self.write_summary(marker)
            self.record_turn(turn=turn, status='ok')
        with learning.connection(self.config) as db:
            report = status(db, self.config)
            self.assertEqual(report['ambiguous_tasks'], 2)
            self.assertEqual(report['attributed_tasks'], 0)
            self.assertEqual(report['current_results'], {'success': 1, 'failure': 1})
            self.assertEqual(db.execute('SELECT COUNT(*) FROM evidence').fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='success'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM outcome_events WHERE kind='verdict' "
                                        "AND length(artifact)=64").fetchone()[0], 2)

    def test_verified_second_attempt_after_no_read_never_counts_as_first(self):
        from scripts import learning_journal, learning_outcomes

        for turn in ('initial', 'retry'):
            self.begin_artifact_turn('codex', 's', turn)
            if turn == 'retry':
                self.write_summary()
            learning.observe(self.project, 'codex', 's', turn, 'assistant', 'Summary ready.',
                             learning.source_inventory(self.config) if turn == 'retry' else [],
                             tool_events=[{'tool': 'write', 'status': 'ok', 'id': 'w'}] if turn == 'retry' else [],
                             capture_facts={'journal': {'task_id': 'same'}})
        with learning.connection(self.config) as db:
            report = learning_journal.status(db, self.config)
            self.assertEqual((report['tasks'], report['attempts'], report['first_pass']), (1, 2, 0))
            config = {**self.config, 'automation': {**self.config['automation'], 'reflect': True}}
            stats = learning_outcomes.status(db, config)['versions'][0]
            self.assertEqual(stats['measured_tasks'], 1)
            self.assertEqual((stats['first_pass'], stats['independently_checked_first_pass']), (0, 0))

    def test_corrected_checked_output_preserves_a_failed_first_pass(self):
        from scripts.learning_journal import status

        self.write_summary('MISSING')
        self.record_turn(turn='failed', status='ok')
        learning.observe(self.project, 'codex', 's1', 'repair', 'user', 'Create a summary from notes.md.', [],
                         capture_facts={'journal': {'task_id': 'same'}})
        self.write_summary()
        learning.observe(self.project, 'codex', 's1', 'repair', 'assistant', 'Summary ready.',
                         learning.source_inventory(self.config), tool_events=[{'tool': 'write', 'status': 'ok', 'id': 'w'}])
        with learning.connection(self.config) as db:
            report = status(db, self.config)
            self.assertEqual(report['first_pass'], 0)
            self.assertEqual(report['current_results'], {'failure': 1, 'success': 1})
            self.assertEqual([r[0] for r in db.execute("SELECT status FROM outcome_events WHERE kind='verdict' ORDER BY seq")],
                             ['failure', 'correction'])

    def test_shared_outputs_withhold_both_overlapping_native_proofs(self):
        for index, order in enumerate((('codex','opencode'), ('opencode','codex'))):
            with self.subTest(order=order):
                for harness in order:
                    self.begin_artifact_turn(harness, harness, str(index))
                # Only one turn writes the artifacts; whichever finishes first
                # must not leave the second turn a usable exclusive window.
                self.write_summary(f'APPROVED {index}')
                for harness in reversed(order):
                    self.complete_artifact_turn(harness, harness, str(index),
                                                tool='read' if harness == 'codex' else 'write')
                    self.assertFalse(learning.verify_artifact(self.project, harness, harness, str(index))['verified'])
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='tool'").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind IN ('failure','success','correction')").fetchone()[0], 0)
        self.begin_artifact_turn('codex', 'sequential', 'clean')
        self.write_summary('APPROVED sequential')
        self.complete_artifact_turn('codex', 'sequential', 'clean')
        proof = learning.verify_artifact(self.project, 'codex', 'sequential', 'clean')
        self.assertTrue(proof['verified'])
        self.assertFalse(proof['inserted'])
        self.assertEqual(proof['proof']['output_window'], 'exclusive')

    def test_failed_registration_blocks_preexisting_and_later_overlapping_proofs(self):
        from scripts.learning_artifact_windows import window_transaction

        self.begin_artifact_turn('codex', 'early-reader', 'a')
        with window_transaction(self.config) as locked:
            self.assertIsNotNone(locked)
            self.begin_artifact_turn('opencode', 'writer', 'b')
        self.write_summary('APPROVED first')
        self.complete_artifact_turn('codex', 'early-reader', 'a', tool='read')
        self.assertFalse(learning.verify_artifact(self.project, 'codex', 'early-reader', 'a')['verified'])

        self.begin_artifact_turn('codex', 'late-reader', 'c')
        self.write_summary('APPROVED later')
        self.complete_artifact_turn('opencode', 'writer', 'b')
        self.complete_artifact_turn('codex', 'late-reader', 'c', tool='read')
        self.assertFalse(learning.verify_artifact(self.project, 'codex', 'late-reader', 'c')['verified'])

        self.begin_artifact_turn('codex', 'independent-writer', 'd')
        self.write_summary('APPROVED independent')
        self.complete_artifact_turn('codex', 'independent-writer', 'd')
        self.assertTrue(learning.verify_artifact(self.project, 'codex', 'independent-writer', 'd')['verified'])

    def test_turn_without_completed_tool_events_releases_its_window(self):
        self.begin_artifact_turn('codex', 'no-tool', 'a')
        self.complete_artifact_turn('codex', 'no-tool', 'a', observed=False)
        self.begin_artifact_turn('opencode', 'writer', 'b')
        self.write_summary()
        self.complete_artifact_turn('opencode', 'writer', 'b')
        self.assertTrue(learning.verify_artifact(self.project, 'opencode', 'writer', 'b')['verified'])

    def test_confirmed_abandonment_releases_only_the_cancelled_window(self):
        from contextlib import nullcontext
        from unittest.mock import patch

        self.begin_artifact_turn('opencode', 'cancelled', 'a')
        with patch('scripts.learning_artifact_windows.window_transaction', return_value=nullcontext(None)):
            with self.assertRaisesRegex(OSError, 'Could not close the cancelled artifact window'):
                learning.observe(self.project, 'opencode', 'cancelled', 'a', 'abandoned', '', [])
        for _ in range(2):
            self.assertFalse(learning.observe(self.project, 'opencode', 'cancelled', 'a', 'abandoned', '', []))
        self.begin_artifact_turn('codex', 'writer', 'b')
        self.write_summary()
        self.complete_artifact_turn('codex', 'writer', 'b')
        self.assertTrue(learning.verify_artifact(self.project, 'codex', 'writer', 'b')['verified'])
        self.assertFalse(learning.verify_artifact(self.project, 'opencode', 'cancelled', 'a')['verified'])

    def test_overlapping_different_paths_keep_both_proofs(self):
        train = self.project / 'evals/train.json'
        data = json.loads(train.read_text())
        data['evals'].append({**data['evals'][0], 'id': 'case-b', 'prompt': 'Create another summary.',
                              'checks': [{'text': 'Separate output exists.', 'type': 'exists',
                                          'file': 'separate.txt'}]})
        write_json(train, data)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.begin_artifact_turn('codex', 'left', 'a')
        self.begin_artifact_turn('opencode', 'right', 'b', prompt='Create another summary.')
        self.write_summary()
        (self.project / 'outputs/separate.txt').write_text('independent')
        self.complete_artifact_turn('codex', 'left', 'a')
        self.complete_artifact_turn('opencode', 'right', 'b')
        self.assertTrue(learning.verify_artifact(self.project, 'codex', 'left', 'a')['verified'])
        self.assertTrue(learning.verify_artifact(self.project, 'opencode', 'right', 'b')['verified'])

    def test_hermes_shared_outputs_cannot_masquerade_as_codex_evidence(self):
        profile = self.home / 'hermes-profile'
        profile.mkdir()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['--hermes-home', str(profile), 'enable', str(self.project),
                                            '--auto-import']), 0)
        self.begin_artifact_turn('hermes', 'other-profile', 'a', profile=profile)
        self.begin_artifact_turn('codex', 'project', 'b')
        self.write_summary()
        self.complete_artifact_turn('hermes', 'other-profile', 'a', profile=profile)
        self.complete_artifact_turn('codex', 'project', 'b', tool='read')
        result = learning.import_hermes(self.project, profile, completed_session='other-profile', automatic=True)
        self.assertEqual(result['observations'], 2)  # A tool call and its activity summary, with no proof.
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE json_extract(details,'$.proof') IS NOT NULL")
                             .fetchone()[0], 0)

    def test_other_profile_cannot_close_a_writer_before_reader_registers_its_baseline(self):
        from unittest.mock import patch

        from scripts import learning_observations

        profile = self.home / 'hermes-profile'
        profile.mkdir()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['--hermes-home', str(profile), 'enable', str(self.project),
                                            '--auto-import']), 0)
        self.begin_artifact_turn('codex', 'writer', 'a')
        snapshot = learning_observations._output_snapshot
        paused = False

        def complete_writer_after_reading_baseline(*args):
            nonlocal paused
            before = snapshot(*args)
            if not paused:
                paused = True
                self.write_summary()
                self.complete_artifact_turn('codex', 'writer', 'a')
            return before

        with patch.object(learning_observations, '_output_snapshot', complete_writer_after_reading_baseline):
            self.begin_artifact_turn('hermes', 'reader', 'b', profile=profile)
        self.complete_artifact_turn('hermes', 'reader', 'b', profile=profile, tool='read')
        learning.import_hermes(self.project, profile, completed_session='reader', automatic=True)
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE json_extract(details,'$.proof') IS NOT NULL")
                             .fetchone()[0], 0)

    def test_hermes_import_binds_proof_and_tool_checks_to_same_profile(self):
        profile = self.home / 'hermes-profile'
        profile.mkdir()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['--hermes-home', str(profile), 'enable', str(self.project),
                                            '--auto-import']), 0)
        self.begin_artifact_turn('hermes', 'shared-id', 'a', profile=profile)
        self.write_summary()
        self.complete_artifact_turn('hermes', 'shared-id', 'a', profile=profile)
        self.assertEqual(learning.import_hermes(self.project, profile, completed_session='shared-id',
                                                automatic=True)['observations'], 3)
        with learning.connection(self.config) as db:
            evidence = [(row['kind'], json.loads(row['details'])) for row in
                        db.execute("SELECT kind,details FROM observations WHERE harness='hermes' ORDER BY id")]
        self.assertEqual([kind for kind, _ in evidence], ['tool', 'turn_facts', 'success'])
        self.assertEqual(len({detail['hermes_profile'] for _, detail in evidence}), 1)
        self.assertEqual(evidence[-1][1]['proof']['output_window'], 'exclusive')

        second = self.home / 'hermes-profile-two'
        second.mkdir()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['--hermes-home', str(second), 'enable', str(self.project),
                                            '--auto-import']), 0)
        self.begin_artifact_turn('hermes', 'shared-id', 'a', profile=second)
        self.write_summary('APPROVED second')
        self.complete_artifact_turn('hermes', 'shared-id', 'a', profile=second)
        self.assertEqual(learning.import_hermes(self.project, second, completed_session='shared-id',
                                                automatic=True)['observations'], 3)
        self.assertEqual(learning.import_hermes(self.project, second, completed_session='shared-id',
                                                automatic=True)['observations'], 0)
        with learning.connection(self.config) as db:
            pairs = db.execute("SELECT witness,details FROM observations WHERE harness='hermes' AND kind='tool'"
                               " ORDER BY id").fetchall()
        self.assertEqual(len(pairs), 2)
        tool_witnesses = [json.loads(row['witness']) for row in pairs]
        self.assertEqual(tool_witnesses[0][:5], tool_witnesses[1][:5])
        self.assertNotEqual(tool_witnesses[0][5], tool_witnesses[1][5])

    def test_proof_grades_the_bytes_it_hashes_even_when_a_read_can_observe_a_rewrite(self):
        from hashlib import sha256

        path = self.project / 'outputs/summary.txt'
        profile = self.home / 'hermes-profile'
        profile.mkdir()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['--hermes-home', str(profile), 'enable', str(self.project),
                                            '--auto-import']), 0)
        original_read_text = Path.read_text

        def read_during_rewrite(current, *args, **kwargs):
            if current != path:
                return original_read_text(current, *args, **kwargs)
            metadata = current.stat()
            try:
                current.write_text('Incomplete report.')
                return original_read_text(current, *args, **kwargs)
            finally:
                current.write_bytes(original)
                os.utime(current, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))

        for harness, profile_home in (('codex', None), ('opencode', None), ('hermes', profile)):
            with self.subTest(harness=harness):
                self.begin_artifact_turn(harness, 'snapshot', 'a', profile=profile_home)
                self.write_summary(f'APPROVED complete report for {harness}')
                original = path.read_bytes()
                with patch.object(Path, 'read_text', read_during_rewrite):
                    self.complete_artifact_turn(harness, 'snapshot', 'a', profile=profile_home)
                if profile_home:
                    learning.import_hermes(self.project, profile_home, completed_session='snapshot', automatic=True)
                with learning.connection(self.config) as db:
                    receipt, = db.execute("SELECT kind,details FROM observations WHERE harness=? AND session='snapshot' "
                                          "AND kind IN ('failure','success','correction')", (harness,)).fetchall()
                details = json.loads(receipt['details'])
                self.assertEqual(receipt['kind'], 'success')
                self.assertEqual(details['proof']['artifacts']['summary.txt'], sha256(original).hexdigest())
                self.assertTrue(all(check['passed'] for check in details['checks']))

    def test_capture_does_not_follow_a_replaced_project_directory(self):
        from scripts.learning_observations import _capture_outputs

        self.write_summary()
        nested = self.project / 'nested'
        (nested / 'outputs').mkdir(parents=True)
        (nested / 'outputs/summary.txt').write_text('APPROVED')
        redirected = self.project / 'redirected'
        redirected.mkdir()
        (redirected / 'outputs').symlink_to(self.project / 'outputs', target_is_directory=True)
        alias = self.home / 'replaced'
        alias.symlink_to(self.project, target_is_directory=True)
        checks = [{'type': 'exists', 'text': 'Find report', 'file': 'summary.txt'}]
        self.assertIsNotNone(_capture_outputs(self.project, checks, evaluate=True))
        self.assertIsNotNone(_capture_outputs(nested, checks, evaluate=True))
        for path in (alias, alias / 'nested', redirected):
            with self.subTest(path=path):
                self.assertIsNone(_capture_outputs(path, checks, evaluate=True))

    def test_completed_tool_turn_records_multi_check_proof_and_idempotent_evidence(self):
        outputs = self.project / 'outputs'
        outputs.mkdir()
        (outputs / 'summary.txt').write_text('APPROVED content\n')
        (outputs / 'meta.json').write_text('{}\n')
        self.record_turn()
        with learning.connection(self.config) as db:
            row = db.execute("SELECT * FROM observations WHERE kind='success'").fetchone()
            evidence = db.execute("SELECT * FROM evidence WHERE origin='tool_check'").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(evidence['origin'], 'tool_check')
            self.assertEqual(evidence['reproducible'], 1)
            details = json.loads(row['details'])
            self.assertEqual(len(details['case']['checks']), 2)
            self.assertEqual(set(details['proof']['artifacts']), {'summary.txt', 'meta.json'})
            self.assertNotIn('APPROVED content', row['details'])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='tool'").fetchone()[0], 1)
        # Duplicate native completion does not add a second proof.
        self.record_turn()
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='success'").fetchone()[0], 1)
            cases, _ = derived_cases(db.execute('SELECT * FROM observations ORDER BY id').fetchall())
        self.assertEqual(len(cases), 1)
        self.assertEqual(len(cases[0]['checks']), 2)
        self.assertEqual(cases[0]['files'][0]['source'], str((self.project / 'evals/notes.md').resolve()))
        proof = json.loads(row['details'])['proof']
        self.assertEqual(proof['dataset_sha256'], self.config['automation_inputs']['cases']['demo-topic']['train']['sha256'])

    def test_manual_recheck_cannot_attribute_changed_outputs_to_earlier_turn(self):
        outputs = self.project / 'outputs'
        outputs.mkdir()
        (outputs / 'summary.txt').write_text('wrong content\n')
        (outputs / 'meta.json').write_text('{}\n')
        self.record_turn(status='timeout')
        failure = learning.verify_artifact(self.project, 'codex', 's1', 't1', case_id='case-a')
        self.assertEqual((failure['verified'], failure['kind']), (True, 'failure'))
        self.assertFalse(failure['inserted'])  # The automatic completion already stored this exact proof.
        (outputs / 'summary.txt').write_text('APPROVED content\n')
        stale = learning.verify_artifact(self.project, 'codex', 's1', 't1', case_id='case-a')
        self.assertFalse(stale['verified'])
        self.record_turn(turn='t2', status='ok')
        correction = learning.verify_artifact(self.project, 'codex', 's1', 't2', case_id='case-a')
        self.assertEqual((correction['verified'], correction['kind']), (True, 'correction'))
        (outputs / 'summary.txt').unlink()
        stale = learning.verify_artifact(self.project, 'codex', 's1', 't1', case_id='case-a')
        self.assertFalse(stale['verified'])
        with learning.connection(self.config) as db:
            kinds = [row[0] for row in db.execute(
                "SELECT kind FROM evidence WHERE origin='tool_check' ORDER BY id")]
        self.assertEqual(kinds, ['failure', 'correction'])

    def test_long_approved_prompt_uses_captured_case_identity(self):
        train = self.project / 'evals/train.json'
        data = json.loads(train.read_text())
        prompt = ('Create a summary from notes.md. ' + 'Keep the owner-approved formatting. ' * 28).strip()
        data['evals'][0]['prompt'] = prompt
        write_json(train, data)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        outputs = self.project / 'outputs'
        outputs.mkdir()
        (outputs / 'summary.txt').write_text('APPROVED content\n')
        (outputs / 'meta.json').write_text('{}')

        self.record_turn(prompt=prompt)
        with learning.connection(self.config) as db:
            user = db.execute("SELECT excerpt FROM messages WHERE role='user'").fetchone()
            self.assertLess(len(user['excerpt']), len(prompt))
            snapshot = db.execute('SELECT case_id,dataset_sha256 FROM artifact_turn_snapshots').fetchone()
            self.assertEqual(snapshot['case_id'], 'case-a')
            evidence = db.execute("SELECT details FROM observations WHERE kind='success'").fetchone()
            self.assertIsNotNone(evidence)
            proof = json.loads(evidence['details'])['proof']
            self.assertEqual(proof['dataset_sha256'], snapshot['dataset_sha256'])
        self.assertTrue(learning.verify_artifact(self.project, 'codex', 's1', 't1')['verified'])
        self.assertFalse(learning.verify_artifact(self.project, 'codex', 's1', 't1', case_id='case-h')['verified'])

        learning.observe(self.project, 'codex', 's2', 't2', 'user', prompt, [])
        train.write_text(json.dumps(data, separators=(',', ':')))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        (outputs / 'summary.txt').write_text('APPROVED new content\n')
        (outputs / 'meta.json').write_text('{"new":true}')
        learning.observe(self.project, 'codex', 's2', 't2', 'assistant', 'The summary is ready.',
                         learning.source_inventory(self.config),
                         tool_events=[{'id': 's2-tool', 'tool': 'terminal', 'status': 'ok'}])
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence WHERE origin='tool_check'").fetchone()[0], 1)

    def test_no_case_match_no_symlink_and_changed_fixture_are_not_evidence(self):
        outputs = self.project / 'outputs'
        outputs.mkdir()
        (outputs / 'summary.txt').write_text('APPROVED\n')
        (outputs / 'meta.json').write_text('{}')
        self.record_turn(prompt='Create a summary from another input.')
        self.assertFalse(learning.verify_artifact(self.project, 'codex', 's1', 't1')['verified'])
        (outputs / 'summary.txt').unlink()
        (outputs / 'summary.txt').symlink_to(self.project / 'evals/notes.md')
        self.record_turn(session='s2', turn='t2')
        self.assertFalse(learning.verify_artifact(self.project, 'codex', 's2', 't2')['verified'])
        (self.project / 'evals/notes.md').write_text('Changed fixture.\n')
        (outputs / 'summary.txt').unlink()
        (outputs / 'summary.txt').write_text('APPROVED\n')
        self.record_turn(session='s3', turn='t3')
        self.assertFalse(learning.verify_artifact(self.project, 'codex', 's3', 't3')['verified'])
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence WHERE origin='tool_check'").fetchone()[0], 0)

    def test_unbound_native_check_is_observed_but_not_credited_to_a_skill(self):
        outputs = self.project / 'outputs'
        outputs.mkdir()
        (outputs / 'summary.txt').write_text('APPROVED content\n')
        (outputs / 'meta.json').write_text('{}\n')
        self.record_turn(bound=False)
        with learning.connection(self.config) as db:
            row = db.execute("SELECT * FROM observations WHERE kind='success'").fetchone()
            self.assertIsNotNone(row)
            self.assertIsNone(row['skill'])
            self.assertIsNone(row['version'])
            proof = json.loads(row['details'])['proof']
            self.assertNotIn('skill', proof)
            self.assertNotIn('version', proof)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM evidence WHERE origin='tool_check'").fetchone()[0], 0)

    def test_standalone_inspection_checks_current_approved_bytes_without_writing(self):
        def inspect(phase):
            stream = io.StringIO()
            with patch.object(learning, 'connection', side_effect=AssertionError('inspection opened a journal')):
                with redirect_stdout(stream):
                    self.assertEqual(learning.main(['verify-artifact', str(self.project), '--topic',
                                                    'demo-topic', '--case', 'case-a', '--inspect', phase]), 0)
            return json.loads(stream.getvalue())

        before = inspect('before')
        self.assertTrue(before['inspected'])
        self.assertEqual(before['phase'], 'before')
        self.assertIsNone(before['passed'])
        self.assertEqual(before, inspect('before'))
        self.assertFalse(inspect('after')['inspected'])
        self.write_summary('Incomplete summary')
        failed = inspect('after')
        self.assertTrue(failed['inspected'])
        self.assertFalse(failed['passed'])
        self.write_summary('APPROVED summary')
        after = inspect('after')
        self.assertTrue(after['passed'])
        self.assertEqual(after['phase'], 'after')
        for key in ('input_hash', 'dataset_sha256', 'config_sha256'):
            self.assertEqual(before[key], failed[key])
            self.assertEqual(failed[key], after[key])
        states = {point['output_state_sha256'] for point in (before, failed, after)}
        self.assertEqual(len(states), 3)
        (self.project / 'evals/notes.md').write_text('Changed after approval.')
        self.assertFalse(inspect('after')['inspected'])

    def test_artifact_inspection_rejects_unpinned_input_links(self):
        source = self.project / 'evals/notes.md'
        outside = self.home / 'outside.md'
        outside.write_bytes(source.read_bytes())
        self.assertTrue(learning.verify_artifact(self.project, topic='demo-topic', case_id='case-a',
                                                 inspect='before')['inspected'])
        source.unlink()
        os.link(outside, source)
        self.assertFalse(learning.verify_artifact(self.project, topic='demo-topic', case_id='case-a',
                                                  inspect='before')['inspected'])

    def test_cli_standalone_path_records_manual_proof_without_fake_session_or_skill(self):
        outputs = self.project / 'outputs'
        outputs.mkdir()
        (outputs / 'summary.txt').write_text('APPROVED content\n')
        (outputs / 'meta.json').write_text('{}\n')

        def verify():
            stream = io.StringIO()
            with redirect_stdout(stream):
                self.assertEqual(learning.main(['verify-artifact', str(self.project), '--topic',
                                                'demo-topic', '--case', 'case-a']), 0)
            return json.loads(stream.getvalue())

        first = verify()
        self.assertEqual((first['verified'], first['provenance'], first['passed']), (True, 'manual', True))
        self.assertTrue(first['inserted'])
        self.assertFalse(verify()['inserted'])
        train_path = self.project / 'evals/train.json'
        train_path.write_text(json.dumps(json.loads(train_path.read_text()), separators=(',', ':')))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        reformatted = verify()
        self.assertFalse(reformatted['inserted'])
        self.assertEqual(reformatted['proof']['input_hash'], first['proof']['input_hash'])
        self.assertNotEqual(reformatted['proof']['dataset_sha256'], first['proof']['dataset_sha256'])
        with learning.connection(self.config) as db:
            row = db.execute('SELECT * FROM artifact_proofs').fetchone()
            self.assertEqual(row['provenance'], 'manual')
            details = json.loads(row['details'])
            proof = details['proof']
            self.assertEqual(proof['topic'], 'demo-topic')
            self.assertEqual(proof['case_id'], 'case-a')
            self.assertNotIn('session', proof)
            self.assertNotIn('skill', proof)
            self.assertNotIn('version', proof)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM observations').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM evidence').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
