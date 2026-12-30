import json
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import isolated_home
from scripts import learning_curator as curator
from scripts.utils import tree_hash


class LearningCuratorTest(unittest.TestCase):
    def setUp(self):
        self.owner = self.enterContext(isolated_home())
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.skills = self.root / ".agents/skills"
        self.skills.mkdir(parents=True)
        self.source = self.skills / "generated-skill"
        self.source.mkdir()
        (self.source / "SKILL.md").write_text(
            "---\nname: generated-skill\ndescription: Generated example.\n---\n\n"
            "Use this durable procedure for local generated packages.\n", encoding="utf-8")
        self.state = Path(self.temp.name) / "learning-state"
        self.candidate_id = "candidate-1"

    def applied_candidate(self, *, kind="new", status="applied_verified", created=True):
        candidate = self.state / "candidates" / self.candidate_id
        candidate.mkdir(parents=True, exist_ok=True)
        record = {
            "id": self.candidate_id,
            "name": "generated-skill",
            "kind": kind,
            "status": status,
            "target_path": str(self.source),
            "candidate_hash": tree_hash(self.source),
            "created_at": 100,
            "promotion": {"source": str(self.source), "created": created},
        }
        (candidate / "candidate.json").write_text(json.dumps(record), encoding="utf-8")

    def test_report_is_dry_run_and_uses_local_discovery(self):
        self.assertFalse((self.root / ".skillcraft").exists())
        report = curator.dispatch("report", root=self.root, state_dir=self.state)
        self.assertEqual(report["status"], "ok")
        self.assertEqual([(item["name"], item["source"]) for item in report["inventory"]],
                         [("generated-skill", ".agents/skills/generated-skill")])
        self.assertFalse(report["policy"]["automatic_archival"])
        self.assertTrue(self.source.is_dir())
        self.assertFalse((self.root / ".skillcraft").exists())

    def test_archive_and_restore_move_the_whole_package(self):
        self.applied_candidate()
        result = curator.dispatch("archive", root=self.root, skill="generated-skill",
                                  source=".agents/skills/generated-skill", state_dir=self.state)
        self.assertEqual(result["status"], "archived")
        archived = self.root / result["archived_path"]
        self.assertTrue((archived / "SKILL.md").is_file())
        self.assertFalse(self.source.exists())

        restored = curator.dispatch("restore", root=self.root, archive_id=result["archive_id"],
                                    state_dir=self.state)
        self.assertEqual(restored["status"], "restored")
        self.assertEqual((self.source / "SKILL.md").read_text(encoding="utf-8").splitlines()[1],
                         "name: generated-skill")

    def test_explicit_enrollment_can_restore_an_archived_source_from_the_cli(self):
        from scripts import learning

        self.applied_candidate()
        path = self.root / learning.CONFIG
        path.parent.mkdir()
        path.write_text(json.dumps({'schema_version': 1, 'enabled': True, 'selection': 'explicit',
                                    'skills': {'generated-skill': {'source': '.agents/skills/generated-skill'}}}))
        expected = tree_hash(self.source)

        def command(*args):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(0, learning.main(args))
            return json.loads(output.getvalue())

        with (patch.object(learning, 'learning_state', return_value=self.state),
              patch.object(Path, 'home', return_value=self.root.parent.resolve())):
            command('confirm-project', str(self.root.resolve()))
            command('enable', str(self.root))
            archived = command('archive', str(self.root), 'generated-skill',
                               '--source', '.agents/skills/generated-skill')
            self.assertFalse(self.source.exists())
            self.assertEqual({}, learning.config_for(self.root)['skills'])
            restored = command('restore', str(self.root), archived['archive_id'])
            self.assertEqual('restored', restored['status'])
            self.assertEqual(expected, tree_hash(self.source))
            self.assertIn('generated-skill', learning.config_for(self.root)['skills'])

    def test_owner_preference_protects_the_generated_package(self):
        from scripts.learning_defaults import PREFERENCES
        from scripts.utils import write_json

        self.applied_candidate()
        write_json(self.owner / PREFERENCES, {'skills': {self.source.name: {'protect_from_archive': True}}})
        with self.assertRaisesRegex(ValueError, 'curator_protected_from_archive'):
            curator.dispatch('archive', root=self.root, skill=self.source.name,
                             source='.agents/skills/generated-skill', state_dir=self.state)
        self.assertTrue(self.source.is_dir())

    def test_archive_protection_is_inherited_and_accepts_explicit_false(self):
        from scripts import learning

        self.applied_candidate()
        config = self.root / learning.CONFIG
        config.parent.mkdir()
        name = self.source.name
        source = self.source.relative_to(self.root).as_posix()
        raw = {'schema_version': 1, 'enabled': True, 'selection': 'all',
               'defaults': {'protect_from_archive': True}, 'skills': {name: {}}}
        config.write_text(json.dumps(raw))
        item, = curator.dispatch('report', root=self.root, state_dir=self.state)['inventory']
        self.assertTrue(item['selected_for_learning'])
        self.assertFalse(item['archive_eligible'])
        self.assertIn('protected_from_archive', item['archive_blockers'])
        with self.assertRaisesRegex(ValueError, 'curator_protected_from_archive'):
            curator.dispatch('archive', root=self.root, skill=name, source=source, state_dir=self.state)
        self.assertTrue(self.source.exists())
        self.assertEqual([], curator.dispatch('report', root=self.root, state_dir=self.state)['archives'])

        for invalid in (1, 'true', None):
            raw['skills'][name]['protect_from_archive'] = invalid
            config.write_text(json.dumps(raw))
            with self.assertRaisesRegex(ValueError, 'protect_from_archive must be boolean'):
                learning.config_for(self.root, enrolling=True)

        raw['skills'][name]['protect_from_archive'] = False
        config.write_text(json.dumps(raw))
        archived = curator.dispatch('archive', root=self.root, skill=name, source=source, state_dir=self.state)
        self.assertEqual('archived', archived['status'])

    def test_archive_rereads_protection_after_record_is_prepared(self):
        from scripts import learning

        self.applied_candidate()
        config = self.root / learning.CONFIG
        config.parent.mkdir()
        name = self.source.name
        source = self.source.relative_to(self.root).as_posix()
        raw = {'schema_version': 1, 'enabled': True, 'selection': 'all',
               'skills': {name: {'protect_from_archive': False}}}
        config.write_text(json.dumps(raw))
        atomic_json = curator._atomic_json

        def apply_protection(path, value):
            atomic_json(path, value)
            if any(entry['status'] == 'prepared' for entry in value['archives'].values()):
                raw['skills'][name]['protect_from_archive'] = True
                config.write_text(json.dumps(raw))

        with patch.object(curator, '_atomic_json', side_effect=apply_protection):
            with self.assertRaisesRegex(ValueError, 'curator_protected_from_archive'):
                curator.dispatch('archive', root=self.root, skill=name, source=source, state_dir=self.state)
        self.assertTrue(self.source.exists())
        self.assertEqual([], curator.dispatch('report', root=self.root, state_dir=self.state)['archives'])

    def test_archive_requires_skillcraft_created_provenance(self):
        with self.assertRaisesRegex(ValueError, "requires_applied_created"):
            curator.dispatch("archive", root=self.root, skill="generated-skill",
                             source=".agents/skills/generated-skill", state_dir=self.state)
        self.assertTrue(self.source.is_dir())

    def test_applied_checked_is_eligible_provenance(self):
        self.applied_candidate(status="applied_checked")
        result = curator.dispatch("archive", root=self.root, skill="generated-skill",
                                  source=".agents/skills/generated-skill", state_dir=self.state)
        self.assertEqual(result["status"], "archived")

    def test_revision_chain_preserves_created_package_provenance(self):
        self.applied_candidate()
        initial_hash = tree_hash(self.source)
        (self.source / "SKILL.md").write_text(
            "---\nname: generated-skill\ndescription: Updated example.\n---\n\nUpdated procedure.\n",
            encoding="utf-8")
        revision = self.state / "candidates" / "candidate-2"
        revision.mkdir(parents=True)
        record = {
            "id": "candidate-2", "name": "generated-skill", "kind": "revision",
            "status": "applied_checked", "target_path": str(self.source),
            "candidate_hash": tree_hash(self.source), "source_hash": initial_hash,
            "created_at": 200,
            "promotion": {"source": str(self.source), "created": False},
        }
        (revision / "candidate.json").write_text(json.dumps(record), encoding="utf-8")
        result = curator.dispatch("archive", root=self.root, skill="generated-skill",
                                  source=".agents/skills/generated-skill", state_dir=self.state)
        self.assertEqual(result["candidate_ids"], ["candidate-1", "candidate-2"])

    def test_manual_change_breaks_created_package_lineage(self):
        self.applied_candidate()
        (self.source / "SKILL.md").write_text("manual owner edit", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "requires_applied_created"):
            curator.dispatch("archive", root=self.root, skill="generated-skill",
                             source=".agents/skills/generated-skill", state_dir=self.state)

    def test_automatic_revision_respects_pin_scope_and_defers_on_lock_contention(self):
        curator.dispatch("pin", root=self.root, skill="generated-skill",
                         source=".agents/skills/generated-skill", state_dir=self.state)
        sibling = self.skills / "other-skill"
        sibling.mkdir()
        with self.assertRaisesRegex(ValueError, "pinned"), curator.automatic_revision(self.root, self.source):
            self.fail("Pinned source was accepted")
        with curator.automatic_revision(self.root, sibling):
            with self.assertRaisesRegex(ValueError, "busy"), curator.automatic_revision(self.root, sibling):
                self.fail("A second writer entered the Curator lock")

    def test_archive_preserves_the_original_version_during_an_automatic_revision(self):
        from scripts.learning_promotion import promote

        self.applied_candidate()
        original = tree_hash(self.source)
        candidate = self.root / 'updated'
        candidate.mkdir()
        (candidate / 'SKILL.md').write_text((self.source / 'SKILL.md').read_text() + 'Revised.\n')
        rename = curator._rename_noreplace

        def finish_archive(source, target):
            with self.assertRaisesRegex(ValueError, 'busy'):
                promote(source, candidate, original, self.root / 'separate-worker', curator_root=self.root)
            rename(source, target)

        with patch.object(curator, '_rename_noreplace', side_effect=finish_archive):
            result = curator.dispatch('archive', root=self.root, skill=self.source.name,
                                      source='.agents/skills/generated-skill', state_dir=self.state)
        curator.dispatch('restore', root=self.root, archive_id=result['archive_id'], state_dir=self.state)
        self.assertEqual(tree_hash(self.source), original)

    def test_pin_protects_package_from_archive(self):
        self.applied_candidate()
        curator.dispatch("pin", root=self.root, skill="generated-skill",
                         source=".agents/skills/generated-skill", state_dir=self.state)
        report = curator.dispatch("report", root=self.root, state_dir=self.state)
        self.assertTrue(report["inventory"][0]["pinned"])
        self.assertFalse(report["inventory"][0]["archive_eligible"])
        with self.assertRaisesRegex(ValueError, "pinned_skill"):
            curator.dispatch("archive", root=self.root, skill="generated-skill",
                             source=".agents/skills/generated-skill", state_dir=self.state)
        self.assertEqual(curator.dispatch("unpin", root=self.root, skill="generated-skill")["status"],
                         "unpinned")

    def test_restore_refuses_destination_conflict_and_modified_archive(self):
        self.applied_candidate()
        result = curator.dispatch("archive", root=self.root, skill="generated-skill",
                                  source=".agents/skills/generated-skill", state_dir=self.state)
        self.source.mkdir()
        with self.assertRaisesRegex(ValueError, "destination_exists"):
            curator.dispatch("restore", root=self.root, archive_id=result["archive_id"], state_dir=self.state)
        self.source.rmdir()
        archived = self.root / result["archived_path"]
        (archived / "SKILL.md").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "hash_mismatch"):
            curator.dispatch("restore", root=self.root, archive_id=result["archive_id"], state_dir=self.state)

    def test_inventory_reports_same_name_duplicate_across_local_roots(self):
        other_root = self.root / ".codex/skills/generated-skill"
        other_root.mkdir(parents=True)
        (other_root / "SKILL.md").write_text(
            "---\nname: generated-skill\ndescription: Another copy.\n---\n", encoding="utf-8")
        report = curator.dispatch("report", root=self.root, state_dir=self.state)
        self.assertTrue(any(item["signal"] == "same_name" for item in report["duplicates"]))

    def test_report_keeps_complete_discovery_with_explicit_learning_selection(self):
        other_root = self.root / ".codex/skills/generated-skill"
        other_root.mkdir(parents=True)
        (other_root / "SKILL.md").write_text(
            "---\nname: generated-skill\ndescription: Another copy.\n---\n", encoding="utf-8")
        config_dir = self.root / ".skillcraft"
        config_dir.mkdir()
        (config_dir / "learning.json").write_text(json.dumps({
            "schema_version": 1,
            "enabled": True,
            "selection": "explicit",
            "skills": {"generated-skill": {"source": ".agents/skills/generated-skill"}},
        }), encoding="utf-8")

        report = curator.dispatch("report", root=self.root, state_dir=self.state)

        inventory = {(item["name"], item["source"]): item for item in report["inventory"]}
        self.assertEqual(set(inventory), {
            ("generated-skill", ".agents/skills/generated-skill"),
            ("generated-skill", ".codex/skills/generated-skill"),
        })
        self.assertTrue(inventory[("generated-skill", ".agents/skills/generated-skill")]
                        ["selected_for_learning"])
        self.assertFalse(inventory[("generated-skill", ".codex/skills/generated-skill")]
                         ["selected_for_learning"])
        self.assertTrue(any(item["signal"] == "same_name" for item in report["duplicates"]))
        with self.assertRaisesRegex(ValueError, "not_in_local_inventory"):
            curator.dispatch("archive", root=self.root, skill="generated-skill",
                             source=".codex/skills/generated-skill", state_dir=self.state)

    def test_excluded_duplicate_remains_reported_but_cannot_be_pinned_or_archived(self):
        other_root = self.root / ".codex/skills/generated-skill"
        other_root.mkdir(parents=True)
        (other_root / "SKILL.md").write_text(
            "---\nname: generated-skill\ndescription: Another copy.\n---\n", encoding="utf-8")
        config_dir = self.root / ".skillcraft"
        config_dir.mkdir()
        (config_dir / "learning.json").write_text(json.dumps({
            "schema_version": 1,
            "enabled": True,
            "selection": "all",
            "exclude": ["generated-skill"],
            "skills": {},
        }), encoding="utf-8")

        report = curator.dispatch("report", root=self.root, state_dir=self.state)

        self.assertEqual(len(report["inventory"]), 2)
        self.assertFalse(any(item["selected_for_learning"] for item in report["inventory"]))
        self.assertTrue(any(item["signal"] == "same_name" for item in report["duplicates"]))
        with self.assertRaisesRegex(ValueError, "not_in_local_inventory"):
            curator.dispatch("pin", root=self.root, skill="generated-skill",
                             source=".agents/skills/generated-skill", state_dir=self.state)
        with self.assertRaisesRegex(ValueError, "not_in_local_inventory"):
            curator.dispatch("archive", root=self.root, skill="generated-skill",
                             source=".agents/skills/generated-skill", state_dir=self.state)

    def test_ambiguous_all_selection_remains_reported_but_cannot_be_curated(self):
        other_root = self.root / ".codex/skills/generated-skill"
        other_root.mkdir(parents=True)
        (other_root / "SKILL.md").write_text(
            "---\nname: generated-skill\ndescription: Another copy.\n---\n", encoding="utf-8")
        config_dir = self.root / ".skillcraft"
        config_dir.mkdir()
        (config_dir / "learning.json").write_text(json.dumps({
            "schema_version": 1,
            "enabled": True,
            "selection": "all",
            "skills": {},
        }), encoding="utf-8")

        report = curator.dispatch("report", root=self.root, state_dir=self.state)

        self.assertEqual(len(report["inventory"]), 2)
        self.assertFalse(any(item["selected_for_learning"] for item in report["inventory"]))
        self.assertTrue(any(item["signal"] == "same_name" for item in report["duplicates"]))
        with self.assertRaisesRegex(ValueError, "not_in_local_inventory"):
            curator.dispatch("archive", root=self.root, skill="generated-skill",
                             source=".agents/skills/generated-skill", state_dir=self.state)

    def test_rejects_linked_source(self):
        linked_parent = self.root / ".agents/skills/linked"
        linked_parent.symlink_to(self.source, target_is_directory=True)
        with self.assertRaises(ValueError):
            curator.dispatch("archive", root=self.root, skill="linked",
                             source=".agents/skills/linked", state_dir=self.state)


if __name__ == "__main__":
    unittest.main()
