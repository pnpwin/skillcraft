import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import learning, learning_promotion, learning_worker
from scripts.utils import digest, tree_hash, write_json


class LearningAutomaticCode(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp).resolve()
        self.source, self.candidate = self.root / 'before', self.root / 'after'
        for root in (self.source, self.candidate):
            (root / 'scripts').mkdir(parents=True)
            (root / 'SKILL.md').write_text('A skill\n')
        (self.source / 'scripts' / 'updated.py').write_text('before = True\n')
        (self.candidate / 'scripts' / 'updated.py').write_text('after = True\n')
        (self.candidate / 'scripts' / 'created.py').write_text('new = True\n')
        self.settings = {'editable': ['SKILL.md', 'scripts/*.py'],
                         'tests': [['python3', '{changed_script}', '--self-test']]}
        self.enterContext(patch.object(learning_worker.sys, 'platform', 'darwin'))

    def test_existing_policy_covers_new_and_changed_scripts(self):
        project = self.root / 'project'
        skill = project / '.agents/skills/example'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('A skill\n')
        policy = project / learning.CONFIG
        write_json(policy, {'schema_version': 1, 'enabled': True,
                           'automation': {'improve': True, 'auto_apply': True},
                           'skills': {'example': {'source': '.agents/skills/example', **self.settings}}})
        state = self.root / 'learning'
        marker = state / 'enabled'
        write_json(marker, {'config_sha256': digest(policy), 'validation': {},
                            'automation': {'cases': {}, 'binary': None}})
        approval = marker.read_bytes()
        with patch.object(learning, 'learning_state', return_value=state):
            config = learning.config_for(project)
        self.assertTrue(config['automation']['auto_apply'])
        settings = config['skills']['example']
        learning_worker.check_revision_paths(config, settings, self.source, self.candidate, scheduled=True)
        tests = learning_worker.automatic_code_tests(settings, self.source, self.candidate)
        self.assertEqual(tests, [
            ['python3', '{candidate}/scripts/created.py', '--self-test'],
            ['python3', '{candidate}/scripts/updated.py', '--self-test'],
        ])
        self.assertEqual(marker.read_bytes(), approval)

    def test_unrelated_test_cannot_supply_behavioral_proof(self):
        self.settings['tests'] = [['python3', 'scripts/updated.py']]
        with self.assertRaisesRegex(ValueError, 'invoke each changed script'):
            learning_worker.automatic_code_tests(self.settings, self.source, self.candidate)

    def test_scheduled_script_paths_still_require_auto_apply_and_editable(self):
        config = {'automation': {'auto_apply': True}}
        with self.assertRaisesRegex(ValueError, 'unapproved path'):
            learning_worker.check_revision_paths(config, {'editable': ['scripts/updated.py']},
                                                 self.source, self.candidate, scheduled=True)
        with self.assertRaisesRegex(ValueError, 'unapproved path'):
            learning_worker.check_revision_paths({'automation': {'auto_apply': False}}, self.settings,
                                                 self.source, self.candidate, scheduled=True)

    def test_failed_publication_guard_preserves_active_version(self):
        before = tree_hash(self.source)

        def review():
            raise ValueError('scope changed')

        with self.assertRaisesRegex(ValueError, 'scope changed'):
            learning_promotion.promote(self.source, self.candidate, before, self.root / 'state',
                                       expected_candidate_hash=tree_hash(self.candidate), before_write=review)
        self.assertEqual(tree_hash(self.source), before)
        self.assertFalse((self.source / 'scripts' / 'created.py').exists())
