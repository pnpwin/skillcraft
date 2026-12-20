"""Admission and transcript boundaries of the local Hermes history reader."""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/skillcraft/skills/skillcraft"))

from scripts import hermes_session_history as history


class HermesSessionHistoryTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.profile = root / "profile"
        self.project = root / "project"
        self.other = root / "other"
        for directory in (self.profile, self.project, self.other):
            directory.mkdir()
        self.db_path = self.profile / "state.db"
        with self.write_db() as db:
            db.executescript("""
                CREATE TABLE sessions(
                    id TEXT PRIMARY KEY, source TEXT, created_source TEXT, cwd TEXT,
                    parent_session_id TEXT, hidden INTEGER DEFAULT 0,
                    git_metadata_generation INTEGER DEFAULT 0
                );
                CREATE TABLE messages(
                    id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, message_uid TEXT,
                    platform_message_id TEXT, finish_reason TEXT, tool_call_id TEXT, tool_calls TEXT,
                    active INTEGER DEFAULT 1, compacted INTEGER DEFAULT 0, _compressed_summary INTEGER DEFAULT 0,
                    display_kind TEXT, display_order INTEGER, absorbed_message_uids TEXT, api_content TEXT
                );
                CREATE TABLE session_admissions(
                    seq INTEGER PRIMARY KEY, admission_id TEXT UNIQUE, target_session_id TEXT,
                    status TEXT, outcome TEXT
                );
            """)
            self.session(db)

    @contextmanager
    def write_db(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            yield db

    def session(self, db, session_id="native-session", *, cwd=None, source="tui", parent=None, generation=0):
        db.execute(
            """INSERT INTO sessions(id, source, created_source, cwd, parent_session_id, git_metadata_generation)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (session_id, source, source, str(cwd or self.project), parent, generation),
        )

    def message(self, db, role, uid, text=None, *, session="native-session", **fields):
        row = dict(session_id=session, role=role, message_uid=uid, content=text, **fields)
        names = ", ".join(row)
        placeholders = ", ".join("?" for _ in row)
        return db.execute(f"INSERT INTO messages ({names}) VALUES ({placeholders})", tuple(row.values())).lastrowid

    def pair(self, db, uid, *, prompt="do the task", answer="done", reason="stop", **user_fields):
        self.message(db, "user", uid, prompt, **user_fields)
        self.message(db, "assistant", uid + "-reply", answer, finish_reason=reason,
                     session=user_fields.get("session", "native-session"))

    def read(self, sessions=("native-session",), *, options=None, **kwargs):
        return history.read_hermes_history(
            self.project, list(sessions), {"profile": self.profile, **(options or {})}, **kwargs
        )

    def test_selects_stable_native_uids_and_only_hydrates_selected_turns_and_context(self):
        with self.write_db() as db:
            self.pair(db, "early")
            self.pair(db, "previous")
            self.pair(db, "target")
            self.pair(db, "later")
        trace = []
        original_open = history.open_history_db

        @contextmanager
        def traced(*args):
            with original_open(*args) as db:
                db.set_trace_callback(trace.append)
                yield db

        marker = self.db_path.read_bytes()
        with patch.object(history, "open_history_db", traced):
            result = self.read(turn_ids=["target"])
        self.assertEqual(self.db_path.read_bytes(), marker)
        self.assertEqual([turn["id"] for turn in result[0]["turns"]], ["previous", "target"])
        self.assertEqual(result[0]["turns"][-1], {
            "id": "target", "user": "do the task", "assistant": "done", "assistant_uid": "target-reply",
        })
        reads = [statement for statement in trace if statement.startswith("SELECT id, content")]
        self.assertEqual(len(reads), 1)
        self.assertIn("(3,4,5,6)", reads[0])

    def test_admits_all_sessions_and_calls_scope_checker_before_indexing_messages(self):
        nested = self.project / "nested"
        nested.mkdir()
        link = self.project / "foreign-link"
        link.symlink_to(self.other, target_is_directory=True)
        with self.write_db() as db:
            self.session(db, "nested", cwd=nested)
            self.session(db, "foreign", cwd=link)
            self.session(db, "child", parent="native-session")
            self.session(db, "moved", generation=2)
            self.session(db, "automatic", source="cron")
        calls = []

        def scope_check(cwd):
            calls.append(cwd)

        with patch.object(history, "_message_index", return_value=[]) as index:
            for denied in ("foreign", "child", "moved", "automatic", "missing"):
                with self.subTest(denied=denied), self.assertRaises(ValueError):
                    self.read(("nested", denied), scope_check=scope_check)
                index.assert_not_called()
                self.assertEqual(calls, [nested])
                calls.clear()
            self.read(("nested",), scope_check=scope_check)
            index.assert_called_once()
            self.assertEqual(calls, [nested])

    def test_rejects_bad_tool_chains_and_requires_terminal_non_synthetic_response(self):
        with self.write_db() as db:
            for uid in ("working", "unmatched", "malformed", "invalid-call", "bad-order"):
                self.message(db, "user", uid, "do the task")
                if uid == "bad-order":
                    self.message(db, "tool", uid + "-too-early", "orphan result", tool_call_id="call-1")
                calls = {
                    "malformed": "[broken",
                    "invalid-call": '["neither an object nor valid embedded JSON"]',
                }.get(uid, json.dumps([{"id": "call-1", "private": "tool argument"}]))
                self.message(db, "assistant", uid + "-call", tool_calls=calls)
                if uid != "unmatched":
                    self.message(db, "tool", uid + "-result", "tool output", tool_call_id="call-1")
                self.message(db, "assistant", uid + "-reply", "answer", finish_reason="stop")
            self.pair(db, "incomplete", reason="length")
            self.pair(db, "automated", display_kind="background_process")
            self.pair(db, "synthetic", prompt="[System: Continue now. Execute the required tool calls.]")
            self.pair(db, "compressed", compacted=1)
            self.pair(db, "failed", reason="stop")
            self.message(db, "assistant", "failure-notice", "This turn did not complete", display_kind="failed_turn")
        result = self.read()
        self.assertEqual([turn["id"] for turn in result[0]["turns"]], ["working"])

    def test_returns_owner_tail_and_marks_cancelled_unfinished_or_inactive_turns_unknown(self):
        with self.write_db() as db:
            db.execute("UPDATE sessions SET source = 'oneshot', created_source = 'oneshot'")
            for uid, outcome in (("chosen", "completed"), ("cancelled", "cancelled"), ("later", "completed")):
                db.execute(
                    """INSERT INTO session_admissions(admission_id, target_session_id, status, outcome)
                       VALUES (?, 'native-session', 'terminal', ?)""",
                    (uid, outcome),
                )
                self.pair(db, uid, prompt=uid + " text", platform_message_id=uid)
            self.message(db, "user", "rewound", "old input", active=0)
            self.message(db, "user", "unfinished", "possibly another decision")
        result = self.read(turn_ids=["chosen"], include_owner_input=True)[0]
        self.assertEqual([turn["id"] for turn in result["turns"]], ["chosen"])
        self.assertEqual(result["owner_inputs"], [
            {"turn": "chosen", "text": "chosen text"},
            {"turn": "cancelled", "text": None},
            {"turn": "later", "text": "later text"},
            {"turn": "rewound", "text": None},
            {"turn": "unfinished", "text": None},
        ])

    def test_reordered_owner_input_cannot_hide_a_later_withdrawal(self):
        with self.write_db() as db:
            self.pair(db, "withdraw", prompt="Withdraw this rule.")
            self.pair(db, "chosen", prompt="Remember this rule.")
            db.execute("UPDATE messages SET display_order = CASE WHEN id < 3 THEN id + 2 ELSE id - 2 END")
        result = self.read()[0]
        self.assertEqual([turn["id"] for turn in result["turns"]], ["chosen", "withdraw"])
        with self.assertRaisesRegex(ValueError, "order"):
            self.read(turn_ids=["chosen"], include_owner_input=True)

    def test_unmaterialized_native_submission_blocks_owner_input(self):
        with self.write_db() as db:
            self.pair(db, "chosen")
            db.execute("""INSERT INTO session_admissions(admission_id, target_session_id, status)
                          VALUES ('not-yet-persisted', 'native-session', 'queued')""")
        with self.assertRaisesRegex(ValueError, "complete native Hermes owner-input tail"):
            self.read(turn_ids=["chosen"], include_owner_input=True)
        self.assertEqual(len(self.read(turn_ids=["chosen"])[0]["turns"]), 1)

    def test_rejects_invalid_missing_or_duplicate_selectors_and_applies_limits(self):
        with self.write_db() as db:
            self.pair(db, "first")
            self.pair(db, "second")
            self.pair(db, "second")
            self.pair(db, "4")
        for uid in ("undiscovered", "second", "4", "../invalid"):
            with self.subTest(uid=uid), self.assertRaises(ValueError):
                self.read(turn_ids=[uid])
        with self.assertRaises(ValueError):
            self.read(sessions=("native-session", "native-session"))
        with self.assertRaisesRegex(ValueError, "owner-input tail exceeds"):
            self.read(turn_ids=["first"], include_owner_input=True, options={"max_turns": 2})
        with patch.object(history, "_MAX_READ_BYTES", 1), self.assertRaisesRegex(ValueError, "bounded text read"):
            self.read()
        with patch.object(history, "_MAX_ROWS", 2), self.assertRaisesRegex(ValueError, "bounded message index"):
            self.read()


if __name__ == "__main__":
    unittest.main()
