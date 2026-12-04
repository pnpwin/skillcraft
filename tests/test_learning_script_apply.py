"""Shared static publication tests with real staging, promotion, and rollback."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import learning, learning_candidates, learning_promotion, learning_worker
from scripts.learning_script_apply import publish_script_draft
from scripts.utils import digest, tree_hash, write_json
from tests.revision_review_fixtures import approved_review_response


class ScriptApplyTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        home = Path(directory).resolve()
        self.enterContext(patch.dict(os.environ, {'HOME': str(home), learning.INTERNAL: '0'}))
        self.project = home / 'project'
        self.name = 'script-fixture'
        relative = f'.agents/skills/{self.name}'
        self.source = self.project / relative
        (self.source / 'scripts').mkdir(parents=True)
        self.skill = f'---\nname: {self.name}\ndescription: Report a synthetic fixture.\n---\nReport the fixture marker.\n'
        (self.source / 'SKILL.md').write_text(self.skill)
        self.original = '# Preserve this comment.\nVALUE = "old"\n'
        (self.source / 'scripts/fixture.py').write_text(self.original)
        write_json(self.project / learning.CONFIG, {
            'schema_version': 1, 'enabled': True,
            'skills': {self.name: {'source': relative, 'editable': ['scripts/*.py'],
                                   'harnesses': {'codex': {'model': 'test-model'}}}},
            'automation': {'improve': True, 'reflect': True, 'auto_apply': True, 'ab_before_apply': False},
        })
        self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        self.settings = self.config['skills'][self.name]
        self.marker = self.config['state'] / 'enabled'
        self.approval = digest(self.marker), self.marker.stat().st_mtime_ns
        self.draft = home / 'draft'
        (self.draft / 'scripts').mkdir(parents=True)
        (self.draft / 'SKILL.md').write_text(self.skill)
        self.enterContext(patch.object(learning_promotion, 'verify_code', side_effect=AssertionError('candidate execution')))

    def stage(self, **scripts):
        for name, body in scripts.items():
            (self.draft / 'scripts' / name).write_text(body)
        return learning_candidates.stage_candidate(
            content_path=self.draft, state_dir=self.config['state'], project_root=self.project, name=self.name,
            kind='revision', source_path=self.source, enrolled_source=self.source, requires_manual_apply=True,
        )

    def apply(self, candidate, catalog=None, *, expect_review=True):
        def probe(*_args):
            return catalog or (lambda path, **_: {'path': str(path), 'hash': tree_hash(path), 'enabled': True})

        def review(prompt, output, *_args, **_kwargs):
            return approved_review_response(prompt, output)

        with (patch.object(learning_worker, 'run_model', side_effect=review) as judge,
              patch.object(learning_candidates, 'native_catalog_probe', side_effect=probe)):
            record = publish_script_draft(self.config, candidate, self.settings, origin='reflect')
        if expect_review:
            self.assertTrue(judge.call_args.kwargs['text_only'])
        else:
            judge.assert_not_called()
        return record

    def test_publishes_new_and_changed_scripts_without_running_either(self):
        candidate = self.stage(**{'fixture.py': self.original.replace('old', 'new'),
                                  'extra.py': 'VALUE = "extra"\n'})
        record = self.apply(candidate)
        self.assertEqual('applied_checked', record['status'])
        self.assertEqual('static_review', record['code_verification'])
        self.assertEqual(candidate['candidate_hash'], tree_hash(self.source))
        self.assertEqual(self.approval, (digest(self.marker), self.marker.stat().st_mtime_ns))
        self.assertIn('# Preserve this comment.', (self.source / 'scripts/fixture.py').read_text())
        self.assertTrue((self.source / 'scripts/extra.py').is_file())

    def test_rejects_invalid_syntax_and_removed_comments_before_writing(self):
        for name, contents, reason in [
            ('extra.py', 'return 1\n', 'Invalid Python syntax'),
            ('fixture.py', 'VALUE = "new"\n', 'comment'),
        ]:
            with self.subTest(name=name):
                candidate = self.stage(**{name: contents})
                with self.assertRaisesRegex(ValueError, reason):
                    self.apply(candidate)
                self.assertEqual(candidate['source_hash'], tree_hash(self.source))
                (self.draft / 'scripts' / name).unlink()

    def test_rejects_paths_outside_editable_and_changed_source(self):
        candidate = self.stage(**{'extra.sh': 'printf "old"\n'})
        with self.assertRaisesRegex(ValueError, 'unapproved path'):
            self.apply(candidate)
        (self.draft / 'scripts/extra.sh').unlink()
        candidate = self.stage(**{'extra.py': 'VALUE = "new"\n'})
        (self.source / 'SKILL.md').write_text(self.skill + 'Keep this owner change.\n')
        with self.assertRaisesRegex(ValueError, 'source changed'):
            self.apply(candidate)
        self.assertFalse((self.source / 'scripts/extra.py').exists())

    def test_failed_catalog_probe_restores_the_original(self):
        candidate = self.stage(**{'extra.py': 'VALUE = "new"\n'})
        with self.assertRaisesRegex(ValueError, 'promotion rolled back'):
            self.apply(candidate, catalog=lambda path, **_: {'path': str(path), 'hash': 'wrong', 'enabled': True})
        self.assertEqual(candidate['source_hash'], tree_hash(self.source))

    def test_interrupted_catalog_probe_reuses_exact_static_receipt(self):
        candidate = self.stage(**{'extra.py': 'VALUE = "new"\n'})

        def interrupt(_path, **_kwargs):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.apply(candidate, catalog=interrupt)
        pending, _ = learning_candidates.load_candidate(candidate_id=candidate['id'], state_dir=self.config['state'])
        self.assertEqual('applying', pending['status'])
        self.assertEqual(candidate['candidate_hash'], tree_hash(self.source))

        record = self.apply(candidate, expect_review=False)
        self.assertEqual('applied_checked', record['status'])
        self.assertEqual(pending['revision_review'], record['revision_review'])
