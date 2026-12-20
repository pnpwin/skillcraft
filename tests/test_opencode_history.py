"""Exercise the OpenCode V2 history adapter against a disposable SQLite projection."""

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/skillcraft/skills/skillcraft"))

from scripts import opencode_history


def _id(prefix, number):
    return f"{prefix}_{number:012x}abcdefghijklmn"


class OpenCodeHistoryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.profile = root / "opencode"
        self.profile.mkdir()
        self.project = root / "project"
        self.project.mkdir()
        self.other = root / "other"
        self.other.mkdir()
        self.database = self.profile / "opencode.db"
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY, directory TEXT NOT NULL, parent_id TEXT,
                fork_session_id TEXT, fork_boundary TEXT, revert TEXT, title TEXT, metadata TEXT
            );
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, type TEXT NOT NULL,
                seq INTEGER NOT NULL, data TEXT NOT NULL,
                UNIQUE(session_id, seq)
            );
            CREATE TABLE session_inbox (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, type TEXT NOT NULL,
                enqueued_seq INTEGER NOT NULL, payload TEXT NOT NULL,
                UNIQUE(session_id, enqueued_seq)
            );
        """)
        self.session = _id("ses", 1)
        self.insert_session(self.session, self.project)
        self.seq = 0

    def insert_session(self, session, directory, *, parent=None, fork=None, revert=None,
                       title=None, metadata=None):
        self.db.execute("INSERT INTO session_v2 VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
                        (session, str(directory), parent, fork, revert, title,
                         json.dumps(metadata) if metadata is not None else None))

    def message(self, kind, **data):
        self.seq += 1
        message = _id("msg", self.seq)
        self.db.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?)",
                        (message, self.session, kind, self.seq, json.dumps(data)))
        return message

    def assistant(self, text="Final reply", *, finish="stop", content=None, **data):
        return self.message("assistant", finish=finish, time={"completed": 1},
                            content=[{"type": "text", "text": text}] if content is None else content,
                            **data)

    def turn(self, prompt, reply="Final reply", *, outcome="succeeded", **data):
        message = self.message("user", text=prompt, **data)
        self.assistant(reply)
        self.message("idle", outcome=outcome)
        return message

    def read(self, sessions=None, settings=None, **kwargs):
        self.db.commit()
        return opencode_history.read_opencode_history(
            self.project, [self.session] if sessions is None else sessions,
            {"profile": self.profile, **(settings or {})}, **kwargs,
        )

    def test_overlapping_cli_deliveries_share_exactly_one_entry(self):
        target = self.turn("Remember: For future sessions, always preserve owners in meeting notes.")
        self.db.commit()
        home = self.profile.parent
        env = {"HOME": str(home), "PATH": os.defpath, "XDG_DATA_HOME": str(home)}
        cli = [sys.executable, "-B", str(Path(opencode_history.__file__).with_name("learning.py"))]
        config = self.project / ".skillcraft" / "learning.json"
        config.parent.mkdir()
        config.write_text(json.dumps({
            "schema_version": 1, "enabled": True, "sources": ["sessions"], "selection": "all",
            "automation": {"reflect": True, "create": True, "auto_apply": False, "ab_before_apply": False,
                           "harnesses": {"codex": {"model": "fixture"}}},
        }))
        enabled = subprocess.run([*cli, "enable", str(self.project)], cwd=self.project, env=env,
                                 capture_output=True, check=True, timeout=30)
        journal = Path(json.loads(enabled.stdout)["journal"]) / "journal.sqlite"
        cmd = [*cli, "import-history", str(self.project), "--source", "opencode", "--profile", str(self.profile),
               "--session", self.session, "--turn", target, "--json"]
        preview = subprocess.run([*cmd, "--preview"], env=env, cwd=home, capture_output=True, check=True, timeout=30)
        self.assertEqual(json.loads(preview.stdout)["explicit_rules"], 1)
        with ExitStack() as stack:
            jobs = [stack.enter_context(subprocess.Popen(
                cmd, cwd=home, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )) for _ in range(3)]
            replies = []
            for job in jobs:
                stdout, stderr = job.communicate(timeout=30)
                self.assertEqual(job.returncode, 0, stderr)
                replies.append(json.loads(stdout))
        self.assertCountEqual([row["imported"] for row in replies], [0, 0, 1])
        self.assertCountEqual([row["status"] for row in replies], ["unchanged", "unchanged", "accepted"])
        self.assertEqual({row["queue"][0]["queue_id"] for row in replies}, {1})
        with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT session,turn,harness FROM observations").fetchall(),
                             [(self.session, target, "opencode")])
            self.assertEqual(db.execute("SELECT status FROM after_turn_queue").fetchall(), [("pending",)])
            for table in ("messages", "activity_checkpoints", "outcome_attempts", "request_timings"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)

    def test_selected_turn_plus_prior_complete_and_only_final_public_text(self):
        prior = self.turn("Previous prompt")
        self.turn("Cancelled prompt", outcome="interrupted")
        selected = self.message("user", text="Selected prompt")
        self.assistant("Pre-tool text", finish="tool-calls")
        self.assistant(content=[{"type": "text", "text": "First line"},
                                {"type": "reasoning", "text": "Private reasoning"},
                                {"type": "tool", "state": {"output": "Private tool output"}},
                                {"type": "text", "text": "Synthetic", "synthetic": True},
                                {"type": "text", "text": "Last line"}])
        self.message("idle", outcome="succeeded")
        self.turn("Later prompt")
        self.db.commit()
        before = self.database.read_bytes()
        with patch.object(opencode_history, "_user_text", wraps=opencode_history._user_text) as texts:
            result = self.read(turn_ids=[selected])
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual({call.args[2] for call in texts.call_args_list}, {prior, selected})
        self.assertEqual(result, [{"session": self.session, "turns": [
            {"id": prior, "user": "Previous prompt", "assistant": "Final reply"},
            {"id": selected, "user": "Selected prompt", "assistant": "First line\nLast line"},
        ]}])

    def test_owner_tail_includes_uncertain_inputs_and_pending_queue_as_unknown(self):
        self.turn("Previous prompt")
        selected = self.turn("Selected prompt")
        later = self.turn("Later owner input")
        cancelled = self.turn("Cancelled prompt", outcome="interrupted")
        automated = self.turn("Generated prompt disguised as a user", metadata={"origin": "schedule"})
        attached = self.turn("Unread attachment", files=[{"name": "fixture"}])
        unfinished = self.message("user", text="Unfinished")
        queued = _id("msg", self.seq + 1)
        self.db.execute("INSERT INTO session_inbox VALUES (?, ?, 'user', ?, ?)",
                        (queued, self.session, self.seq + 1, "unread pending payload"))
        results, = self.read(turn_ids=[selected], include_owner_input=True)
        self.assertEqual(results["owner_inputs"], [
            {"turn": selected, "text": "Selected prompt"},
            {"turn": later, "text": "Later owner input"},
            *({"turn": message, "text": None} for message in (cancelled, automated, attached, unfinished, queued)),
        ])

    def test_missing_idle_errors_automation_and_unfinished_output_are_not_turns(self):
        self.message("user", text="No idle")
        self.assistant()
        self.message("user", text="Assistant error")
        self.assistant(error={"type": "fixture"})
        self.message("idle", outcome="succeeded")
        self.turn("Terminal failure", outcome="failed")
        self.turn("Automated", metadata={"source": "job"})
        self.message("synthetic", text="Automated synthetic")
        self.assistant()
        self.message("idle", outcome="succeeded")
        self.message("user", text="Mixed with automation")
        self.message("synthetic", text="Automated synthetic")
        self.assistant()
        self.message("idle", outcome="succeeded")
        captured = self.turn("Actual completed prompt")
        self.message("user", text="Last pending prompt")
        result, = self.read()
        self.assertEqual([turn["id"] for turn in result["turns"]], [captured])

    def test_every_requested_scope_is_checked_before_content_queries(self):
        self.turn("Never read if any requested scope is wrong")
        foreign = _id("ses", 2)
        nested_link = self.project / "elsewhere"
        nested_link.symlink_to(self.other, target_is_directory=True)
        self.insert_session(foreign, nested_link)
        with patch.object(opencode_history, "_turn_index") as index:
            with self.assertRaisesRegex(ValueError, "another project"):
                self.read(sessions=[self.session, foreign])
        index.assert_not_called()

        def denied(directory):
            self.assertEqual(directory, self.project)
            raise ValueError("scope denied")

        with patch.object(opencode_history, "_turn_index") as index:
            with self.assertRaisesRegex(ValueError, "scope denied"):
                self.read(scope_check=denied)
        index.assert_not_called()

    def test_rejects_parent_fork_revert_and_historical_location_change(self):
        for number, fields in enumerate(({"parent": self.session}, {"fork": self.session},
                                         {"revert": "{}"}), 2):
            derived = _id("ses", number)
            self.insert_session(derived, self.project, **fields)
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.read(sessions=[derived])
        self.turn("No longer scoped")
        self.message("location-switched", directory=str(self.other))
        with patch.object(opencode_history, "_user_text") as texts:
            with self.assertRaisesRegex(ValueError, "relocated"):
                self.read()
        texts.assert_not_called()

    def test_rejects_malformed_unknown_and_assistant_selectors(self):
        self.message("user", text="Prompt")
        assistant = self.assistant()
        self.message("idle", outcome="succeeded")
        with self.assertRaisesRegex(ValueError, "native ses_"):
            self.read(sessions=["not-a-session"])
        with self.assertRaisesRegex(ValueError, "not found"):
            self.read(sessions=[_id("ses", 123)])
        with self.assertRaisesRegex(ValueError, "native user msg_"):
            self.read(turn_ids=["made-up-turn"])
        self.assertEqual(self.read(turn_ids=[assistant]), [{"session": self.session, "turns": []}])
        self.db.execute("UPDATE session_message SET id = 'unstable-id' WHERE type = 'user'")
        with self.assertRaisesRegex(ValueError, "native message identity"):
            self.read()

    def test_explicit_session_automation_is_rejected_before_messages(self):
        fixtures = [{"metadata": {"skillcraft": True, "run_id": "fixture-run"}},
                    {"title": "skill-eval fixture-run"}, {"metadata": {"source": "schedule"}}]
        for number, fields in enumerate(fixtures, 2):
            automated = _id("ses", number)
            self.insert_session(automated, self.project, **fields)
            with self.subTest(fields=fields), patch.object(opencode_history, "_turn_index") as index:
                with self.assertRaisesRegex(ValueError, "automation markers"):
                    self.read(sessions=[automated])
                index.assert_not_called()

    def test_fails_closed_when_bounded_index_or_owner_tail_overflows(self):
        selected = self.turn("First prompt")
        self.turn("Second prompt")
        with patch.object(opencode_history, "_MAX_MESSAGES", 5):
            with self.assertRaisesRegex(ValueError, "bounded message index"):
                self.read(turn_ids=[selected])
        with self.assertRaisesRegex(ValueError, "owner-input tail"):
            self.read(settings={"max_turns": 1}, turn_ids=[selected], include_owner_input=True)

    def test_projection_reads_the_committed_wal_snapshot(self):
        self.db.commit()
        with closing(sqlite3.connect(self.database, isolation_level=None)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            selected = self.turn("A committed turn")
            self.db.commit()
            self.assertTrue(self.profile.joinpath("opencode.db-wal").exists())
            # A change made after the session-scope SELECT must not enter this snapshot.
            def replace_text(_directory):
                writer.execute("UPDATE session_message SET data = ? WHERE id = ?",
                               (json.dumps({"text": "New committed turn text"}), selected))

            old, = self.read(scope_check=replace_text)
            new, = self.read()
        self.assertEqual(old["turns"][0]["user"], "A committed turn")
        self.assertEqual(new["turns"][0]["user"], "New committed turn text")


if __name__ == "__main__":
    unittest.main()
