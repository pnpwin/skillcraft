"""Read selected completed turns from OpenCode V2's local projection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from scripts.history_sources import checked_cwd, open_history_db, validated_selection


_SESSION_ID = re.compile(r"ses_[0-9a-f]{12}[0-9A-Za-z]{14}")
_MESSAGE_ID = re.compile(r"msg_[0-9a-f]{12}[0-9A-Za-z]{14}")
_MAX_MESSAGES = 8000
_MAX_TURNS = 2000
_MAX_PARTS = 256
_MAX_TEXT_BYTES = 2_000_000
_MAX_READ_BYTES = 24_000_000

# Only project metadata here. Message text, reasoning and tool payloads are not
# returned by SQLite while determining boundaries and completion.
_MESSAGE_INDEX = """
    SELECT id, type, seq, json_type(data) AS shape,
           CASE WHEN type = 'user' THEN
               json_type(data, '$.text') = 'text'
               AND (COALESCE(json_type(data, '$.metadata'), 'null') = 'null'
                    OR (json_type(data, '$.metadata') = 'object'
                        AND NOT EXISTS (SELECT 1 FROM json_each(data, '$.metadata'))))
           END AS plain_user,
           CASE WHEN type = 'user' THEN
               (json_type(data, '$.files') IS NULL OR json_extract(data, '$.files') = '[]')
               AND (json_type(data, '$.agents') IS NULL OR json_extract(data, '$.agents') = '[]')
               AND (json_type(data, '$.skills') IS NULL OR json_extract(data, '$.skills') = '[]')
           END AS no_attachments,
           CASE WHEN type = 'assistant' THEN
               CASE json_extract(data, '$.finish') WHEN 'stop' THEN 'stop'
                    WHEN 'tool-calls' THEN 'tool-calls' END
           END AS finish,
           CASE WHEN type = 'assistant' THEN
               json_type(data, '$.time.completed') IN ('integer', 'real')
               AND json_extract(data, '$.time.completed') > 0
           END AS completed,
           CASE WHEN type IN ('assistant', 'idle') THEN
               COALESCE(json_type(data, '$.error'), 'null') <> 'null'
               OR COALESCE(json_type(data, '$.metadata.error'), 'null') <> 'null'
           END AS failed,
           CASE WHEN type = 'idle' THEN json_extract(data, '$.outcome') = 'succeeded' END AS succeeded
      FROM session_message WHERE session_id = ? ORDER BY seq LIMIT ?
"""


@dataclass(frozen=True)
class _Turn:
    user_id: str
    assistant_id: str | None
    plain_user: bool
    no_attachments: bool


def _session_scope(db, session_id, project, scope_check):
    row = db.execute(
        """SELECT directory, parent_id, fork_session_id, fork_boundary,
                  revert IS NOT NULL AS reverted
             FROM session_v2 WHERE id = ?""", (session_id,),
    ).fetchone()
    if row is None:
        raise ValueError("An exact OpenCode session ID was not found in the selected profile")
    if any(row[key] is not None for key in ("parent_id", "fork_session_id", "fork_boundary")):
        raise ValueError("OpenCode history requires an original session without a parent or fork")
    if row["reverted"]:
        raise ValueError("OpenCode history requires a session without a pending revert")
    checked_cwd(row["directory"], project, scope_check)
    automated, = db.execute(
        """SELECT title = 'skill-eval' OR title GLOB 'skill-eval *' OR EXISTS (
                 SELECT 1 FROM json_each(metadata)
                  WHERE lower(key) IN ('skillcraft', 'run_id', 'scheduleid', 'schedule_id',
                                       'jobid', 'job_id', 'synthetic', 'automation', 'automated', 'scheduled')
                     OR (lower(key) IN ('origin', 'source', 'trigger') AND lower(value) IN (
                         'automation', 'scheduled', 'schedule', 'job', 'synthetic', 'skillcraft', 'ci'))
             ) FROM session_v2 WHERE id = ?""", (session_id,),
    ).fetchone()
    if automated:
        raise ValueError("OpenCode history requires a session without automation markers")


def _turn_index(db, session_id):
    rows = db.execute(_MESSAGE_INDEX, (session_id, _MAX_MESSAGES + 1)).fetchall()
    if len(rows) > _MAX_MESSAGES:
        raise ValueError("OpenCode session exceeds the bounded message index")
    if any(row["type"] == "location-switched" for row in rows):
        raise ValueError("OpenCode history cannot verify the historical scope of a relocated session")

    turns = []
    user = assistant = None
    blocked = False
    last_seq = -1
    for row in rows:
        kind = row["type"]
        seq = row["seq"]
        if (type(seq) is not int or seq <= last_seq or row["shape"] != "object"
                or not isinstance(row["id"], str) or not _MESSAGE_ID.fullmatch(row["id"])):
            raise ValueError("OpenCode session has an invalid native message identity or sequence")
        last_seq = seq
        if kind == "user":
            if user is not None:
                turns.append(_Turn(user["id"], None, bool(user["plain_user"]), bool(user["no_attachments"])))
            user, assistant, blocked = row, None, False
        elif user is None:
            continue
        elif kind == "idle":
            succeeded = (not blocked and not row["failed"] and row["succeeded"]
                         and assistant is not None and assistant["finish"] == "stop")
            turns.append(_Turn(user["id"], assistant["id"] if succeeded else None,
                               bool(user["plain_user"]), bool(user["no_attachments"])))
            user = assistant = None
        elif kind == "assistant":
            blocked |= (not row["completed"] or bool(row["failed"])
                        or row["finish"] not in ("tool-calls", "stop")
                        or (assistant is not None and assistant["finish"] == "stop"))
            assistant = row
        elif kind not in {"skill", "agent-switched", "model-switched"}:
            # A synthetic/system message or compaction may start or alter execution.
            blocked = True
    if user is not None:
        turns.append(_Turn(user["id"], None, bool(user["plain_user"]), bool(user["no_attachments"])))
    if len(turns) > _MAX_TURNS:
        raise ValueError("OpenCode session exceeds the bounded native turn index")
    return turns


def _queued_owner_inputs(db, session_id, seen_ids, limit):
    rows = db.execute(
        """SELECT id FROM session_inbox WHERE session_id = ? AND type = 'user'
             ORDER BY enqueued_seq LIMIT ?""", (session_id, limit + 1),
    ).fetchall()
    if len(rows) > limit:
        raise ValueError("OpenCode owner-input tail exceeds the bounded turn limit")
    result = []
    for row in rows:
        message_id = row["id"]
        if not isinstance(message_id, str) or not _MESSAGE_ID.fullmatch(message_id) or message_id in seen_ids:
            raise ValueError("OpenCode owner-input queue has an ambiguous native message identity")
        result.append({"turn": message_id, "text": None})
    return result


def _user_text(db, session_id, message_id):
    row = db.execute(
        """SELECT CASE WHEN length(CAST(json_extract(data, '$.text') AS BLOB)) <= ?
                         THEN json_extract(data, '$.text') END
             FROM session_message WHERE session_id = ? AND id = ? AND type = 'user'""",
        (_MAX_TEXT_BYTES, session_id, message_id),
    ).fetchone()
    text = row[0]
    return text if isinstance(text, str) and text.strip() else None


def _assistant_text(db, session_id, message_id):
    rows = db.execute(
        """WITH content AS (
                 SELECT data FROM session_message WHERE session_id = ? AND id = ?
                   AND type = 'assistant' AND length(CAST(data AS BLOB)) <= ?
                   AND json_type(data, '$.content') = 'array'
                   AND json_array_length(data, '$.content') <= ?
             )
             SELECT CASE WHEN json_type(part.value, '$.text') = 'text'
                         THEN json_extract(part.value, '$.text') END
               FROM content, json_each(content.data, '$.content') AS part
              WHERE CASE WHEN part.type = 'object' THEN
                  json_extract(part.value, '$.type') = 'text'
                  AND COALESCE(json_type(part.value, '$.synthetic'), 'false') = 'false' END
              ORDER BY part.key""", (session_id, message_id, 4 * _MAX_TEXT_BYTES, _MAX_PARTS),
    )
    parts = []
    size = 0
    for (text,) in rows:
        if not isinstance(text, str):
            return None
        size += len(text.encode("utf-8")) + 1
        if size > _MAX_TEXT_BYTES:
            return None
        parts.append(text)
    return "\n".join(parts).strip() or None


@dataclass
class _TextBudget:
    remaining: int = _MAX_READ_BYTES

    def account(self, *values):
        self.remaining -= sum(len(value.encode("utf-8")) for value in values if value is not None)
        if self.remaining < 0:
            raise ValueError("Selected OpenCode history exceeds the bounded text-read limit")


def _read_session(db, session_id, targets, limit, include_owner_input, budget):
    turns = _turn_index(db, session_id)
    target_indexes = {index for index, turn in enumerate(turns) if turn.user_id in targets}
    selected = {}
    checked = set()

    def hydrate(index):
        if index in checked:
            return index in selected
        checked.add(index)
        turn = turns[index]
        if turn.assistant_id is None or not turn.plain_user:
            return False
        user = _user_text(db, session_id, turn.user_id)
        assistant = _assistant_text(db, session_id, turn.assistant_id)
        budget.account(user, assistant)
        if user is None or assistant is None:
            return False
        selected[index] = {"id": turn.user_id, "user": user, "assistant": assistant}
        if len(selected) > limit:
            raise ValueError("Selected OpenCode history exceeds the bounded turn limit")
        return True

    if not targets:
        if len(turns) > limit:
            raise ValueError("OpenCode session exceeds the bounded turn limit")
        for index in range(len(turns)):
            hydrate(index)
    else:
        for index in sorted(target_indexes):
            if hydrate(index):
                for prior in range(index - 1, -1, -1):
                    if hydrate(prior):
                        break

    result = {"session": session_id, "turns": [selected[index] for index in sorted(selected)]}
    if include_owner_input:
        owner_inputs = []
        if target_indexes or not targets:
            tail = turns[min(target_indexes, default=0):]
            if len(tail) > limit:
                raise ValueError("OpenCode owner-input tail exceeds the bounded turn limit")
            queued = _queued_owner_inputs(db, session_id, {turn.user_id for turn in turns}, limit - len(tail))
            for turn in tail:
                text = None
                if turn.plain_user and turn.no_attachments and turn.assistant_id is not None:
                    text = _user_text(db, session_id, turn.user_id)
                    budget.account(text)
                owner_inputs.append({"turn": turn.user_id, "text": text})
            owner_inputs.extend(queued)
        result["owner_inputs"] = owner_inputs
    return result


def read_opencode_history(project: Path, session_ids: list[str], settings: dict, *, turn_ids=(),
                          scope_check=None, include_owner_input=False) -> list[dict]:
    """Read a bounded snapshot of normal OpenCode V2 turns in the selected project."""
    targets = validated_selection(session_ids, turn_ids, settings)
    if any(not _SESSION_ID.fullmatch(value) for value in session_ids):
        raise ValueError("OpenCode session IDs must be native ses_ IDs")
    if any(not _MESSAGE_ID.fullmatch(value) for value in targets):
        raise ValueError("OpenCode turn IDs must be native user msg_ IDs")
    limit = settings.get("max_turns", 500)
    if type(limit) is not int or not 1 <= limit <= _MAX_TURNS:
        raise ValueError("OpenCode max_turns must be between 1 and 2,000")
    if type(include_owner_input) is not bool:
        raise ValueError("include_owner_input must be a boolean")
    budget = _TextBudget()
    with open_history_db(settings["profile"], "opencode.db") as db:
        for session_id in session_ids:
            _session_scope(db, session_id, project, scope_check)
        return [_read_session(db, session_id, targets, limit, include_owner_input, budget)
                for session_id in session_ids]
