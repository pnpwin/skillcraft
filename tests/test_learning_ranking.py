import json
import sqlite3
import sys
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import isolated_home
from scripts.learning import SCHEMA as JOURNAL_SCHEMA
from scripts.learning_automation import apply_permissions, parse_automation
from scripts.learning_batch import (
    _ensure_schema, _has_independent_pair, _plan, _ranking_priority,
    _rank_scheduled_candidates, _revision_has_independent_holdout, create_candidate, run_batch,
)
from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA, classify, derived_cases, save_feedback
from scripts.learning_reflection import SCHEMA as REFLECTION_SCHEMA


class LearningRankingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_home())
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

    def confirmed_topics(self, tasks, *, comparison=True, permissions=None, first_check=None):
        raw = {"selection": "all", "automation": dict(
            self.config["automation"], max_candidates_per_batch=1, ab_before_apply=comparison)}
        if permissions is not None:
            raw["automation"]["permissions"] = permissions
        config = apply_permissions(dict(self.config, automation=parse_automation(raw),
                                        sources=["sessions"], managed_defaults=False), raw)
        for i, (topic, owner) in enumerate(tasks):
            session = f"session-{i}"
            prompt = f"Create an action list in {topic}.csv from the meeting notes: {owner} owns this action."
            check = {"file": topic + ".csv", "contains": "Owner"}
            feedback = "I verified it works.\n"
            if first_check and i == 0:
                # The structured check survives even when it is beyond the retained excerpt.
                feedback += "More context. " * 60 + "\n"
                check["contains"] = first_check
            feedback += "[skillcraft-check:" + json.dumps(check) + "]"
            self.db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                            "VALUES('codex',?,'task','assistant','{}')", (session,))
            self.db.execute("INSERT INTO observed_turns VALUES('codex',?,'task',?,'saved')", (session, prompt))
            save_feedback(self.db, "codex", session, "feedback", "task", feedback, classify(feedback), reflect=True)
        return config

    def test_ready_creation_precedes_older_repeated_example_before_the_limit(self):
        config = self.confirmed_topics([("solo", "Ada"), ("solo", "Ada"), ("team", "Mira"), ("team", "Jo")])
        first = _plan(config, self.db, config["automation"], "scope", schedule_pass=2)
        both = _plan(config, self.db, config["automation"], "scope", schedule_pass=2, limit=2)
        self.assertEqual(["team"], [item["name"] for item in first])
        self.assertEqual([("create", "team"), ("create", "solo")],
                         [(item["operation"], item["name"]) for item in both])
        self.assertEqual([2, 1], [len(item["rows"]) for item in both])
        self.assertEqual([4, 5], [_ranking_priority(config, self.db, item) for item in both])

    def test_ready_creation_keeps_the_holdout_and_rejects_source_overlap(self):
        config = self.confirmed_topics([("team", "Ada"), ("team", "Jo"), ("solo", "Mira")])
        item, = _plan(config, self.db, config["automation"], "scope", schedule_pass=2)
        self.assertEqual(("create", "team"), (item["operation"], item["name"]))
        train, holdout = derived_cases(item["rows"])
        self.assertEqual((1, 1), (len(train), len(holdout)))
        self.assertEqual(4, _ranking_priority(config, self.db, item))
        # A staged draft might already have seen either row. Keep its full source check.
        self.assertFalse(_has_independent_pair(config, self.db, "team", item["rows"], candidate={"kind": "new"}))
        self.assertEqual(5, _ranking_priority(config, self.db, dict(item, operation="reflect")))
        rows = [dict(row) for row in item["rows"]]
        rows[0]["case_id"] = holdout[0]["id"]
        self.assertEqual(5, _ranking_priority(config, self.db, dict(item, rows=rows)))
        # A training ID on a held-out row also puts that row in the author's input.
        rows = [dict(row) for row in item["rows"]]
        rows[1]["case_id"] = train[0]["id"]
        self.assertEqual(5, _ranking_priority(config, self.db, dict(item, rows=rows)))

    def test_no_comparison_keeps_reflection_first(self):
        config = self.confirmed_topics([("solo", "Ada"), ("team", "Mira"), ("team", "Jo")], comparison=False)
        with patch("scripts.learning_batch._rank_scheduled_candidates", side_effect=AssertionError):
            first, = _plan(config, self.db, config["automation"], "scope", schedule_pass=2)
        self.assertEqual("reflect", first["operation"])

    def test_denied_comparison_does_not_promote_a_fresh_pair(self):
        config = self.confirmed_topics([("solo", "Ada"), ("team", "Mira"), ("team", "Jo")],
                                       permissions={"comparison": False})
        self.assertTrue(config["automation"]["ab_before_apply"])
        self.assertFalse(config["learning_permissions"]["comparison"])
        first, = _plan(config, self.db, config["automation"], "scope", schedule_pass=2)
        self.assertEqual(("create", "solo"), (first["operation"], first["name"]))

    def test_check_value_containing_held_out_prompt_is_not_independent(self):
        held = "Create an action list in team.csv from the meeting notes: Jo owns this action."
        config = self.confirmed_topics([("team", "Ada"), ("team", "Jo")], first_check=held)
        item, = _plan(config, self.db, config["automation"], "scope", schedule_pass=2)
        train, holdout = derived_cases(item["rows"])
        self.assertNotIn(held, item["rows"][0]["excerpt"])
        self.assertEqual(holdout[0]["prompt"], train[0]["checks"][0]["value"])
        self.assertEqual(5, _ranking_priority(config, self.db, item))

    def test_json_check_keys_also_reach_the_author(self):
        config = self.confirmed_topics([("team", "Ada"), ("team", "Jo")])
        item, = _plan(config, self.db, config["automation"], "scope", schedule_pass=2)
        train, holdout = derived_cases(item["rows"])
        rows = [dict(row) for row in item["rows"]]
        details = json.loads(rows[0]["details"])
        for key, priority in (("owner", 4), (holdout[0]["prompt"], 5)):
            check = {"type": "json_equals", "file": "output.json", "value": {"data": [{key: "Ada"}]}}
            rows[0]["details"] = json.dumps(dict(details, proof={}, case=dict(train[0], checks=[check])))
            self.assertEqual(priority, _ranking_priority(config, self.db, dict(item, rows=rows)))

    def test_second_slot_cannot_author_a_draft_from_a_held_out_check(self):
        held = "Create an action list in team.csv from the meeting notes: Jo owns this action."
        config = self.confirmed_topics([("team", "Ada"), ("team", "Jo"),
                                        ("work", "Luis"), ("work", "Mira")], first_check=held)
        config["automation"]["max_candidates_per_batch"] = 2
        before = self.db.execute("SELECT id,details FROM observations ORDER BY id").fetchall()

        def update(name, settings, rows, batch_id):
            if name == "work":
                return {"status": "no_change"}
            return create_candidate(config, self.db, name, settings, rows, batch_id)

        with patch("scripts.runtime.run_model", side_effect=AssertionError("unexpected author call")) as author:
            result = run_batch(config, self.db, update=update)
        self.assertEqual(["work", "team"], [item["name"] for item in result["items"]])
        author.assert_not_called()
        self.assertEqual("awaiting_checks", result["items"][1]["result"]["status"])
        self.assertNotIn(held, json.dumps(result))
        self.assertEqual(before, self.db.execute("SELECT id,details FROM observations ORDER BY id").fetchall())

    def test_case_id_collision_blocks_authoring_even_without_comparison(self):
        config = self.confirmed_topics([("team", "Ada"), ("team", "Jo")], comparison=False)
        rows = [dict(row) for row in self.db.execute("SELECT * FROM observations ORDER BY id")]
        train, holdout = derived_cases(rows)
        for index, case_id in ((1, train[0]["id"]), (0, holdout[0]["id"])):
            with self.subTest(index=index):
                source = [dict(row) for row in rows]
                source[index]["case_id"] = case_id
                with patch("scripts.runtime.run_model", side_effect=AssertionError("unexpected author call")):
                    result = create_candidate(config, self.db, "team", {}, source, index + 1)
                self.assertEqual("awaiting_checks", result["status"])
                self.assertFalse((self.state / "batches" / str(index + 1) / "team" / "optimizer").exists())

    def test_explicit_datasets_cannot_put_a_held_out_request_in_a_training_check(self):
        config = self.confirmed_topics([("team", "Ada")])
        row = dict(self.db.execute("SELECT * FROM observations").fetchone(), case_id="train")
        long_task = "Create " + "a" * 1300
        minutes = "Prepare minutes using the closed agenda."
        for batch, (held, excerpt) in enumerate((
            ("Build the private action list for the Friday meeting.", None),
            ("[skillcraft-topic:team] Build the agenda.", None),
            ("[skillcraft-case:holdout] " + minutes, minutes),
            ("Build the private action list with fixture token: demo-fixture-value only.", None),
            (long_task, None),
            (long_task, long_task[:700]),
            (long_task, long_task[:500]),
            ("+++", None),
            ("984153068421", {"fixture": 984153068421}),
        ), 1):
            with self.subTest(batch=batch):
                self.assert_disjoint_check_required(config, row, held, excerpt or held, batch)

    def approve_team_tasks(self, config, train, held):
        snapshots = {}
        for split, task in (("train", train), ("holdout", {"prompt": held})):
            path = self.root / f"{split}.json"
            path.write_text(json.dumps({"evals": [{"id": split, **task}]}), encoding="utf-8")
            snapshots[split] = {"path": path.name, "sha256": sha256(path.read_bytes()).hexdigest()}
        config["automation_inputs"] = {"cases": {"team": snapshots}}
        return snapshots

    def assert_disjoint_check_required(self, config, row, held, quote, batch):
        value = quote if isinstance(quote, dict) else {f"Quoted request: {quote} (expected)": "Ada"}
        check = {"type": "json_equals", "file": "output.json", "value": [value]}
        train = {"prompt": "Create the ordinary action list.", "checks": [check]}
        snapshots = self.approve_team_tasks(config, train, held)
        with patch("scripts.runtime.run_model", side_effect=AssertionError("unexpected author call")):
            result = create_candidate(config, self.db, "team", {"automation_inputs": snapshots}, [row], batch)
        self.assertEqual("awaiting_checks", result["status"])
        self.assertNotIn(held, json.dumps(result))
        self.assertFalse(_has_independent_pair(config, self.db, "team", [row], creation_topic="team"))

        # A disjoint check with the same observations remains ready.
        check["value"] = [{"owner": "Ada"}]
        self.approve_team_tasks(config, train, held)
        self.assertTrue(_has_independent_pair(config, self.db, "team", [row], creation_topic="team"))

    def test_explicit_creation_needs_the_same_confirmation_link_as_the_author(self):
        config = self.confirmed_topics([("team", "Ada")])
        row = dict(self.db.execute("SELECT * FROM observations").fetchone())
        prompt = json.loads(row["details"])["prompt"]
        for batch, (case_id, group, ready) in enumerate((
            (None, None, False), ("other", None, False),
            ("train", None, True), (None, row["independent"], True),
        ), 1):
            with self.subTest(batch=batch):
                train = {"prompt": prompt}
                if group:
                    train["group"] = group
                snapshots = self.approve_team_tasks(config, train, "Write a distinct receipt.")
                source = [dict(row, case_id=case_id)]
                self.assertEqual(ready, _has_independent_pair(config, self.db, "team", source, creation_topic="team"))
                with patch("scripts.runtime.run_model", return_value={"status": "stopped"}) as author:
                    result = create_candidate(config, self.db, "team", {"automation_inputs": snapshots}, source, batch)
                self.assertEqual(int(ready), author.call_count)
                if not ready:
                    self.assertEqual("awaiting_checks", result["status"])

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
        source = {"case_id": holdout[0]["id"], "details": "{}", "independent": "different"}
        self.assertFalse(_has_independent_pair(self.config, self.db, "draft", [source], creation_topic="draft"))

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
