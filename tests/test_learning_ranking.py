import json
import sqlite3
import sys
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "plugins/skillcraft/skills/skillcraft"
sys.path.insert(0, str(SCRIPTS))

from scripts.learning import SCHEMA as JOURNAL_SCHEMA
from scripts.learning_batch import (
    _has_independent_pair, _ranking_priority, _rank_scheduled_candidates,
    _revision_has_independent_holdout,
)
from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA
from scripts.learning_reflection import SCHEMA as REFLECTION_SCHEMA
from scripts.learning_batch import _ensure_schema


class LearningRankingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root = base / "project"
        self.root.mkdir()
        self.state = base / "state"
        self.state.mkdir()
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript(JOURNAL_SCHEMA)
        self.db.executescript(OBSERVATION_SCHEMA)
        self.db.executescript(REFLECTION_SCHEMA)
        _ensure_schema(self.db)
        self.config = {
            "root": self.root, "state": self.state, "scope": "project",
            "skills": {}, "approval": {}, "automation_inputs": {},
            "activity_v1": True,
            "automation": {"create": True, "improve": True, "reflect": True,
                           "ab_before_apply": True, "auto_apply": False,
                           "harnesses": {"codex": {"model": "offline-test-model"}}},
        }

    @staticmethod
    def item(operation, name, topic, *, source="observations", rows=None):
        return {
            "operation": operation, "name": name, "topic": topic,
            "source_table": source, "rows": rows or [],
        }

    def test_strongest_item_wins_once_per_skill_before_the_batch_limit(self):
        bound_row = {"id": 1, "skill": "demo", "harness": "codex",
                     "session": "s1", "turn": "t1"}
        items = [
            self.item("create", "demo", "demo"),
            self.item("improve", "demo", "demo", source="evidence"),
            self.item("reflect-verify", "demo", "lesson-1"),
            self.item("reflect", "topic-hash", "demo", rows=[bound_row]),
            self.item("create", "independent", "independent"),
        ]
        priorities = {
            "create:demo": 4,
            "improve:demo": 1,
            "reflect-verify:demo": 0,
            "reflect:topic-hash": 2,
            "create:independent": 3,
        }
        with (patch("scripts.learning_batch._ranking_priority",
                    side_effect=lambda config, db, item: priorities[f"{item['operation']}:{item['name']}"]),
              patch("scripts.learning_batch._candidate_age", return_value=(0, 0, 0, 0))):
            ranked = _rank_scheduled_candidates(self.config, self.db, items)

        self.assertEqual(["reflect-verify", "create"], [item["operation"] for item in ranked])
        self.assertEqual("demo", ranked[0]["name"])
        self.assertEqual("independent", ranked[1]["name"])

    def test_reproducible_revision_with_approved_holdout_outranks_unready_creation(self):
        row = {"id": 4, "kind": "correction", "reproducible": 1, "independent": "case",
               "skill": "demo", "harness": "codex", "session": "s", "turn": "t"}
        revision = self.item("improve", "demo", "demo", source="evidence", rows=[row])
        unready = self.item("create", "new-skill", "new-skill", rows=[{
            "id": 5, "kind": "success", "independent": "other", "details": "{}", "excerpt": "correct",
        }])
        with patch("scripts.learning_batch._revision_has_independent_holdout", return_value=True):
            self.assertEqual(2, _ranking_priority(self.config, self.db, revision))
        self.assertEqual(5, _ranking_priority(self.config, self.db, unready))

    def test_session_revision_readiness_requires_both_independent_splits(self):
        row = {"id": 1, "kind": "correction", "reproducible": 1, "independent": "case"}
        item = self.item("improve", "demo", "demo", source="evidence", rows=[row])
        item.update(settings={}, version="version-1")
        train = [{"id": "train", "prompt": "Prepare the owner list.", "group": "train"}]
        holdout = [{"id": "holdout", "prompt": "Prepare the independent owner list.", "group": "holdout"}]
        with (patch("scripts.learning_worker.scheduled_revision_ready", return_value=True),
              patch("scripts.learning_worker._scheduled_session_inputs", side_effect=[
                  (train, []), (train, [dict(train[0])]), (train, holdout),
              ])):
            self.assertFalse(_revision_has_independent_holdout(self.config, self.db, item))
            self.assertFalse(_revision_has_independent_holdout(self.config, self.db, item))
            self.assertTrue(_revision_has_independent_holdout(self.config, self.db, item))

    def test_approved_pair_readiness_checks_hashes_and_independent_cases(self):
        train = [{"id": "train-1", "prompt": "Prepare a list of meeting actions."}]
        holdout = [{"id": "holdout-1", "prompt": "Prepare a distinct project receipt."}]
        snapshots = {}
        for split, cases in (("train", train), ("holdout", holdout)):
            path = self.root / f"{split}.json"
            path.write_text(json.dumps({"evals": cases}), encoding="utf-8")
            snapshots[split] = {"path": path.name, "sha256": sha256(path.read_bytes()).hexdigest()}
        self.config["automation_inputs"] = {"cases": {"draft": snapshots}}
        self.assertTrue(_has_independent_pair(self.config, self.db, "draft", []))

        holdout_path = self.root / "holdout.json"
        holdout_path.write_text(json.dumps({"evals": train}), encoding="utf-8")
        self.assertFalse(_has_independent_pair(self.config, self.db, "draft", []))
        self.config["automation_inputs"]["cases"]["draft"]["holdout"]["sha256"] = sha256(
            holdout_path.read_bytes()).hexdigest()
        self.assertFalse(_has_independent_pair(self.config, self.db, "draft", []))

        # A stale approved hash also keeps a candidate out of the ready queue.
        holdout_path.write_text(json.dumps({"evals": holdout}), encoding="utf-8")
        self.assertFalse(_has_independent_pair(self.config, self.db, "draft", []))
        self.config["automation_inputs"]["cases"]["draft"]["holdout"]["sha256"] = sha256(
            holdout_path.read_bytes()).hexdigest()
        self.assertTrue(_has_independent_pair(self.config, self.db, "draft", []))

if __name__ == "__main__":
    unittest.main()
