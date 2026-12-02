import tempfile
import unittest
import json
from pathlib import Path

from scripts import learning_candidates, learning_publications, learning_promotion


class LearningPublicationHistory(unittest.TestCase):
    def tree(self, path, text):
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(text, encoding="utf-8")
        return path

    def publish_revision(self, root, index, text, *, origin="manual"):
        project = root / "project"
        target = project / ".agents" / "skills" / "demo"
        proposal = self.tree(root / f"proposal-{index}", text)
        record = learning_candidates.stage_candidate(
            content_path=proposal, state_dir=root / "state", project_root=project,
            name="demo", kind="revision", source_path=target, candidate_id=f"candidate-{index}")
        return learning_candidates.apply_candidate(
            candidate_id=record["id"], state_dir=root / "state", project_root=project,
            manual=True, origin=origin)

    def test_history_is_grouped_with_state_scoped_snapshots_and_rollback_removes_live_event(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            target = project / ".agents" / "skills" / "demo"
            self.tree(target, "before\n")

            first = self.publish_revision(root, 1, "first\n", origin="early")
            first_groups = learning_publications.list_pending_publications(root / "state")
            self.assertEqual(1, len(first_groups))
            self.assertEqual(str(target.resolve()), first_groups[0]["target"])
            first_event = first_groups[0]["events"][0]
            self.assertEqual(first["source_hash"], first_event["before_hash"])
            self.assertEqual("early", first_event["origin"])
            state = (root / "state").resolve()
            self.assertTrue(Path(first_event["before_path"]).is_relative_to(state))
            self.assertTrue(Path(first_event["after_path"]).is_relative_to(state))

            second = self.publish_revision(root, 2, "second\n", origin="strict")
            groups = learning_publications.list_pending_publications(root / "state")
            self.assertEqual(1, len(groups))
            self.assertEqual([first["publication"]["event_id"], second["publication"]["event_id"]],
                             [event["event_id"] for event in groups[0]["events"]])
            self.assertEqual(second["candidate_hash"], groups[0]["events"][-1]["after_hash"])
            excluded = learning_publications.list_pending_publications(
                root / "state", exclude_event_ids={first["publication"]["event_id"]})
            self.assertEqual([second["publication"]["event_id"]],
                             [event["event_id"] for event in excluded[0]["events"]])

            repeated = learning_candidates.apply_candidate(
                candidate_id=second["id"], state_dir=root / "state", project_root=project,
                manual=True, origin="strict")
            self.assertEqual(second["record_revision"], repeated["record_revision"])
            learning_candidates.rollback_candidate(candidate_id=second["id"], state_dir=root / "state")
            after_rollback = learning_publications.list_pending_publications(root / "state")
            self.assertEqual([first["publication"]["event_id"]],
                             [event["event_id"] for event in after_rollback[0]["events"]])

    def test_new_skill_has_unknown_predecessor_and_manual_origin(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            proposal = self.tree(root / "proposal", "new skill\n")
            project = root / "project"
            project.mkdir()
            candidate = learning_candidates.stage_candidate(
                content_path=proposal, state_dir=root / "state", project_root=project,
                name="new-skill", kind="new", candidate_id="new-candidate")
            learning_candidates.apply_candidate(
                candidate_id=candidate["id"], state_dir=root / "state", project_root=project,
                manual=True)
            group = learning_publications.list_pending_publications(root / "state")[0]
            event = group["events"][0]
            self.assertIsNone(event["before_hash"])
            self.assertIsNone(event["before_path"])
            self.assertEqual("manual", event["origin"])

    def test_legacy_scheduled_revision_is_recovered_from_durable_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            source = self.tree(root / "project" / ".agents" / "skills" / "demo", "before\n")
            candidate = self.tree(root / "candidate", "after\n")
            promotion = learning_promotion.promote(
                source, candidate, learning_promotion._tree_hash(source), state,
                expected_candidate_hash=learning_promotion._tree_hash(candidate),
                expected_source_modes=learning_promotion.tree_modes(source),
                expected_candidate_modes=learning_promotion.tree_modes(candidate))
            report_path = state / "revisions" / "checkpoint-1" / "demo" / "report.json"
            report_path.parent.mkdir(parents=True)
            report_path.write_text(json.dumps({
                "skill": "demo", "status": "applied", "scheduled": True, "promotion": promotion,
            }), encoding="utf-8")
            self.assertTrue(learning_promotion._matches_tree(
                Path(promotion["candidate_snapshot"]), promotion["after_hash"], promotion["after_modes"]))
            self.assertEqual(promotion["after_hash"], learning_promotion._tree_hash(source))

            groups = learning_publications.list_pending_publications(state)
            self.assertEqual(1, len(groups))
            event = groups[0]["events"][0]
            self.assertEqual("scheduled", event["origin"])
            self.assertEqual(promotion["before_hash"], event["before_hash"])
            self.assertEqual(promotion["after_hash"], event["after_hash"])
            self.assertEqual("demo", Path(event["after_path"]).name)
            self.assertEqual("demo", Path(event["before_path"]).name)

            source.rename(root / "archived-demo")
            active = learning_candidates.stage_candidate(
                content_path=self.tree(root / "other", "active skill\n"),
                state_dir=state, project_root=root / "project",
                name="active-skill", kind="new", candidate_id="active-candidate")
            published = learning_candidates.apply_candidate(
                candidate_id=active["id"], state_dir=state, project_root=root / "project", manual=True)
            groups = learning_publications.list_pending_publications(state)
            self.assertEqual([published["target_path"]], [group["target"] for group in groups])


if __name__ == "__main__":
    unittest.main()
