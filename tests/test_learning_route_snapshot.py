import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_home, learning_reflection, learning_tasks
from scripts.utils import tree_hash, write_json


class HomeRouteSnapshotTest(unittest.TestCase):
    NAME = 'check-summary'
    RULE = 'Keep each failed check name once.'
    CONDITION = 'When the report has failed check names'
    ORIGINAL = ('---\nname: check-summary\ndescription: Summarize failed check names and list the results.\n---\n\n'
                'List the results of failed checks.\n')

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = root / 'home'
        self.project = root / 'project'
        self.skill = self.home / '.agents/skills' / self.NAME
        self.skill.mkdir(parents=True)
        (self.skill / 'SKILL.md').write_text(self.ORIGINAL)
        self.before = tree_hash(self.skill)
        alias = self.project / '.agents/skills' / self.NAME
        alias.parent.mkdir(parents=True)
        alias.symlink_to(self.skill, target_is_directory=True)
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.dict('os.environ', {learning.INTERNAL: '0'}))
        self.enterContext(patch.object(learning, 'wake'))
        for directory, scope in ((self.home, 'home'), (self.project, 'project')):
            policy = {'schema_version': 1, 'selection': 'all', 'enabled': True, 'scope': scope,
                      'automation': {'reflect': True, 'improve': True, 'auto_apply': True,
                                     'ab_before_apply': False, 'harnesses': {'codex': {'model': 'offline'}}}}
            if scope == 'project':
                policy['linked_skill_roots'] = [str(self.skill.parent)]
            write_json(directory / learning.CONFIG, policy)
            with redirect_stdout(StringIO()):
                self.assertEqual(learning.main(['enable', str(directory)]), 0)
        self.owner = learning.config_for(self.home)
        self.config = learning.config_for(self.project)

    def capture(self, label):
        source, output = f'inputs/{label}.json', f'outputs/{label}.json'
        write_json(self.project / source, [{'name': label, 'status': 'failed'}] * 2)
        prompt = (f'List failed check names for {label}. Input {source} is a JSON array with name and status fields. '
                  f'Write a JSON array of distinct names with status exactly failed to {output} '
                  'using one standalone jq command with redirection.')
        learning.observe(self.project, 'codex', 'test', label, 'user', prompt, [])
        write_json(self.project / output, [label])
        command = f"""jq '[.[] | select(.status == "failed") | .name] | unique' {source} > {output}"""
        event = {'tool': 'command', 'status': 'unknown', 'completed': True, 'id': label,
                 'native_command': {'command': command, 'output': '', 'cwd': str(self.project),
                                    'exit_code': 0, 'start': 4, 'end': 5}}
        # Model a journal with a project binding to the linked skill and no Home read attribution.
        with patch.object(learning_home, 'remember_read'):
            learning.observe(self.project, 'codex', 'test', label, 'assistant', 'The list is ready.',
                             learning.source_inventory(self.config), tool_events=[event])

    def stage(self):
        (self.project / 'outputs').mkdir()
        for label in ('pear', 'plum'):
            self.capture(label)
        target = learning_home.task_target(self.config, self.NAME, (self.skill, self.before))
        with learning.connection(self.config) as db:
            task, = learning_tasks.plan(db, self.config)
            rows = task['rows']
            evidence = learning_reflection._evidence
            self.assertEqual([(row['skill'], row['version']) for row in rows], [(self.NAME, self.before)] * 2)
            lesson = {'lesson_id': 'a' * 64, 'source_ids': [row['id'] for row in rows],
                      'task_results': {str(row['id']): json.loads(row['details'])['native_result']['proof_hash']
                                       for row in rows},
                      'task_evidence': [{'id': row['id'], 'input': evidence(row)['request'],
                                         'result': evidence(row)['verified_expectations'][0], 'failure': ''}
                                        for row in rows],
                      'task_policy': self.config['fingerprint'], 'status': 'routed_to_home', 'name': self.NAME,
                      'reason': 'Duplicate failed checks should appear once in the output.',
                      'rule': self.RULE, 'applies_when': self.CONDITION}
            lesson['home_witness'] = learning_home.stage_task_lesson(db, self.config, target, lesson, rows, lesson)
            learning_reflection._persist(db, lesson['lesson_id'], task['topic'], rows, lesson)

    def review(self, prompt, output, model, **kwargs):
        payload = json.loads(prompt.split('\n', 1)[1])
        if 'changes' in payload:
            coverage = [{**{key: change[key] for key in ('change_id', 'source_anchor', 'candidate_anchor')},
                         'verdict': 'approve', 'rationale': 'The exact change keeps only distinct check names.'}
                        for change in payload['changes']]
            response = {'verdict': 'approve', 'summary': 'Checked.', 'coverage': coverage}
        else:
            response = {'verdict': 'supported', 'condition': self.CONDITION, 'rule': self.RULE}
        write_json(output / 'response.txt', response)
        return {'status': 'completed'}

    def reflect(self, prompt, output, model, **kwargs):
        with learning.connection(self.owner) as db:
            row, = db.execute('SELECT id FROM observations WHERE kind=?', (learning_home.TASK_KIND,)).fetchall()
        write_json(output / 'response.txt', {
            'decision': 'draft', 'reason': 'Require distinct names in reports of failed checks.',
            'applies_when': self.CONDITION, 'rule': self.RULE, 'matches': [self.NAME],
            'source_ids': [row['id']], 'name': self.NAME, 'skill_md': '', 'old_text': '', 'new_text': '',
        })
        return {'status': 'completed'}

    def publish(self, *, change_original=False):
        catalog_hashes = []

        def catalog(path, *, harness):
            digest = tree_hash(path)
            catalog_hashes.append(digest)
            if change_original:
                backup, = (self.owner['state'] / 'promotion').glob('*/snapshots/before-*')
                (backup / 'SKILL.md').write_text(self.ORIGINAL + 'Unexpected change.\n')
            return {'path': str(path), 'harness': harness, 'hash': digest}

        with (patch('scripts.learning_batch.due', return_value=False),
              patch('scripts.runtime.run_model', side_effect=self.reflect),
              patch('scripts.learning_worker.run_model', side_effect=self.review),
              patch('scripts.learning_candidates.native_catalog_probe', return_value=catalog)):
            self.stage()
            report = learning_home.process_task_lessons(self.owner, self.project)
        intake, = report['intake']
        self.assertEqual(intake['status'], 'received', intake)
        result, = report['review'][0]['items']
        self.assertEqual(len(catalog_hashes), 1, result)
        self.assertNotEqual(catalog_hashes[0], self.before)
        return result

    def test_native_proof_remains_valid_when_the_reviewed_home_revision_is_installed(self):
        result = self.publish()
        self.assertEqual(result['status'], 'applied_checked', result)
        self.assertIn(self.RULE, (self.skill / 'SKILL.md').read_text())

    def test_changed_original_snapshot_cannot_confirm_the_home_revision(self):
        result = self.publish(change_original=True)
        self.assertNotEqual(result['status'], 'applied_checked', result)


if __name__ == '__main__':
    unittest.main()
