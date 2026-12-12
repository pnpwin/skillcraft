import io
import json
from contextlib import redirect_stdout
from hashlib import sha256
from unittest import TestCase

from scripts import learning
from scripts.learning_experience_evidence import episodes, task_successes
from scripts.utils import write_json
from tests import test_learning_experience as experience


class TaskSuccessTests(TestCase):
    setUp = experience.LearningExperienceTests.setUp
    enable_native_inspections = experience.LearningExperienceTests.enable_native_inspections
    capture_inspection = experience.LearningExperienceTests.capture_inspection
    capture_repair = experience.LearningExperienceTests.capture

    def capture_task(self, case, session, *, harness='codex', turn='t1', profile=None,
                     passed=True, observed_writer=True, tool_status='ok', event_id=None):
        """Generate and verify a single artifact turn through the journal entry points."""
        contract = self.cases[case]
        output = self.project / 'outputs' / contract['checks'][0]['file']
        output.unlink(missing_ok=True)
        learning.observe(self.project, harness, session, turn, 'user', contract['prompt'], [], hermes_home=profile)
        data = contract['checks'][0]['value']
        write_json(output, data if passed else data[:-1])
        op = '.' if passed else '.[:-1]'
        command = f"jq '{op}' evals/{case}.json > outputs/{output.name}" if observed_writer else 'true'
        event = {'id': event_id or f'{session}-{turn}', 'tool': 'terminal', 'status': tool_status, 'completed': True,
                 'native_command': {'command': command, 'output': '', 'cwd': str(self.project),
                                    'exit_code': 0, 'start': 1, 'end': 2}}
        config = learning.config_for(self.project, hermes_home=profile) if profile else self.config
        learning.observe(self.project, harness, session, turn, 'assistant', 'I checked the saved rows.',
                         learning.source_inventory(config), hermes_home=profile, tool_events=[event])
        return harness, session, turn

    def test_reads_real_native_artifact_writer_and_inspection_receipts(self):
        self.enable_native_inspections(distinct_outputs=True)
        writer = self.capture_task('case-a', 'writer')
        self.capture_inspection('case-b', 'inspected', outcomes=(True,))
        inspected = ('codex', 'inspected', 'case-b-0')
        with learning.connection(self.config) as db:
            successes = task_successes(db, self.config)
            self.assertEqual(list(successes), [writer, inspected])
            record = successes[writer]
            row = db.execute('SELECT * FROM observations WHERE id=?', (record['id'],)).fetchone()
            self.assertEqual(row['kind'], 'success')
            self.assertEqual(record['skill'], 'report-rows')
            self.assertEqual(record['topic'], 'report-rows')
            self.assertEqual(record['version'], row['version'])
            self.assertEqual(record['events'], [sha256(b'writer-t1').hexdigest()])
            self.assertEqual(record['checks'], ['Include the complete row multiset.'])
            self.assertEqual(record['family'], successes[inspected]['family'])
            self.assertNotEqual(record['input'], successes[inspected]['input'])
            self.assertNotEqual(record['proof_hash'], successes[inspected]['proof_hash'])
            self.assertEqual(len(successes[inspected]['events']), 3)
            json.dumps(list(successes.values()))

    def test_cross_harness_repetition_and_reverification_do_not_add_an_input(self):
        first = self.capture_task('case-a', 'first')
        repeat = self.capture_task('case-a', 'repeat', harness='opencode')
        replay = learning.verify_artifact(self.project, *repeat)
        self.assertTrue(replay['verified'])
        self.assertFalse(replay['inserted'])
        other = self.capture_task('case-b', 'different', harness='opencode')
        with learning.connection(self.config) as db:
            native_rows = db.execute("SELECT COUNT(*) FROM observations WHERE kind='success'").fetchone()[0]
            self.assertEqual(native_rows, 3)
            self.assertEqual(list(task_successes(db, self.config)), [first, other])

    def test_skips_failed_unattributed_imported_and_stale_receipts(self):
        self.capture_task('case-a', 'failed', passed=False)
        self.capture_task('case-b', 'exit-only', observed_writer=False)
        self.capture_task('case-c', 'imported')
        with learning.connection(self.config) as db:
            db.execute("UPDATE observations SET details=json_set(details,'$.history_import',1) "
                       "WHERE kind='success' AND session='imported'")
            self.assertEqual(task_successes(db, self.config), {})
            db.execute("UPDATE observations SET details=json_remove(details,'$.history_import') WHERE session='imported'")
            self.assertEqual(len(task_successes(db, self.config)), 1)
            self.assertEqual(task_successes(db, {**self.config, 'automation_needs_approval': True}), {})
            write_json(self.project / 'evals' / 'case-c.json', ['drift'])
            self.assertEqual(task_successes(db, self.config), {})

    def test_checked_repairs_and_holdout_do_not_become_task_successes(self):
        self.capture_repair('case-a', 'repair', learning.source_inventory(self.config))
        self.capture_task('case-a', 'repeated-repair-input')
        self.capture_task('holdout', 'holdout')
        with learning.connection(self.config) as db:
            self.assertEqual(sum(map(len, episodes(db, self.config).values())), 1)
            self.assertEqual(task_successes(db, self.config), {})

    def test_accepts_a_checked_correction_without_an_existing_repair_episode(self):
        self.capture_task('case-a', 'failed', passed=False)
        checked = self.capture_task('case-a', 'other-session')
        with learning.connection(self.config) as db:
            self.assertEqual(episodes(db, self.config), {})
            record = task_successes(db, self.config)[checked]
            self.assertEqual(db.execute('SELECT kind FROM observations WHERE id=?', (record['id'],)).fetchone()[0],
                             'correction')
            (self.skill / 'SKILL.md').write_text(self.original + '\nA changed skill version.\n')
            self.assertEqual(task_successes(db, self.config), {})

    def test_protects_a_holdout_file_copied_into_a_check_label(self):
        self.cases['case-a']['checks'][0]['text'] = 'SC_PRIVATE_HOLDOUT_FIXTURE_CANARY'
        self.enable_native_inspections(distinct_outputs=True)
        self.capture_task('case-a', 'contains-holdout')
        with learning.connection(self.config) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='success'").fetchone()[0], 1)
            self.assertEqual(task_successes(db, self.config), {})

    def test_requires_the_linked_completed_tool_event(self):
        self.capture_task('case-a', 'missing-event')
        with learning.connection(self.config) as db:
            self.assertEqual(len(task_successes(db, self.config)), 1)
            db.execute("UPDATE observations SET details=json_set(details,'$.completed',json('false')) WHERE kind='tool'")
            self.assertEqual(task_successes(db, self.config), {})
            db.execute("UPDATE observations SET details=json_set(details,'$.completed',json('true'),'$.status','error') "
                       "WHERE kind='tool'")
            self.assertEqual(task_successes(db, self.config), {})
            db.execute("DELETE FROM observations WHERE kind='tool'")
            self.assertEqual(task_successes(db, self.config), {})

    def test_imports_only_an_unambiguous_native_hermes_profile(self):
        for name in ('one', 'two'):
            profile = self.home / name
            profile.mkdir()
            with redirect_stdout(io.StringIO()):
                self.assertEqual(learning.main(['--hermes-home', str(profile), 'enable', str(self.project),
                                                '--auto-import']), 0)
            turn = self.capture_task('case-a', 'same', harness='hermes', profile=profile)
            learning.import_hermes(self.project, profile, completed_session='same', automatic=True)
            with learning.connection(self.config) as db:
                self.assertEqual(list(task_successes(db, self.config)), [turn] if name == 'one' else [])
