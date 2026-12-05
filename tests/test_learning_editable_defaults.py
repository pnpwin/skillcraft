import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.learning import approval_record, config_for
from scripts.learning_editable import DEFAULT_EDITABLE, effective_editable


class EditableDefaultApprovalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'home'
        self.root = self.home / 'project'
        self.skill = self.root / '.agents/skills/example-skill'
        self.skill.mkdir(parents=True)
        (self.skill / 'SKILL.md').write_text('---\nname: example-skill\n---\n', encoding='utf-8')
        (self.root / '.skillcraft').mkdir()
        self.config_path = self.root / '.skillcraft/learning.json'
        self.enterContext(patch.object(Path, 'home', return_value=self.home))

    def configure(self, *, selection='explicit', skill_settings=None, defaults=None):
        raw = {'schema_version': 1, 'enabled': True, 'selection': selection,
               'skills': {'example-skill': {'source': '.agents/skills/example-skill',
                                             **(skill_settings or {})}}}
        if defaults is not None:
            raw['defaults'] = defaults
        self.config_path.write_text(json.dumps(raw), encoding='utf-8')

    def approve(self, *, legacy=False):
        config = config_for(self.root, enrolling=True)
        record = approval_record(config)
        if legacy:
            record.pop('editable_defaults')
        config['state'].mkdir(parents=True, exist_ok=True)
        (config['state'] / 'enabled').write_text(json.dumps(record), encoding='utf-8')

    def test_enable_marker_approves_default_and_legacy_marker_does_not(self):
        self.configure()
        self.approve()
        approved = config_for(self.root)
        self.assertEqual(DEFAULT_EDITABLE, approved['skills']['example-skill']['editable'])

        self.approve(legacy=True)
        legacy = config_for(self.root)
        self.assertNotIn('editable', legacy['skills']['example-skill'])

    def test_explicit_skill_override_replaces_default_including_empty_list(self):
        for value in (['references/*.md'], []):
            with self.subTest(value=value):
                self.configure(skill_settings={'editable': value})
                self.approve()
                approved = config_for(self.root)
                self.assertEqual(value, approved['skills']['example-skill']['editable'])

    def test_explicit_all_selection_default_is_preserved(self):
        self.skill = self.root / '.agents/skills/example-skill'
        (self.root / '.skillcraft/learning.json').write_text(json.dumps({
            'schema_version': 1, 'enabled': True, 'selection': 'all',
            'defaults': {'editable': []}, 'skills': {},
        }), encoding='utf-8')
        self.approve()
        approved = config_for(self.root)
        self.assertEqual([], approved['skills']['example-skill']['editable'])

    def test_resolver_distinguishes_absent_from_explicit_empty_scope(self):
        self.assertIsNone(effective_editable({}))
        self.assertEqual([], effective_editable({'editable': []}, defaults_approved=True))
        self.assertEqual(DEFAULT_EDITABLE, effective_editable({}, defaults_approved=True))


if __name__ == '__main__':
    unittest.main()
