"""Read selected local Hermes turns from an existing native SQLite profile."""

from collections import Counter
import json
from pathlib import Path
import sqlite3

from scripts.history_sources import checked_cwd, native_id, open_history_db, validated_selection

_LOCAL_SOURCES = {"cli", "tui", "desktop", "oneshot"}
_FINAL_REASONS = {"stop", "end_turn"}
_MAX_ROWS = 8000
_MAX_MESSAGE_BYTES = 2_000_000
_MAX_READ_BYTES = 24_000_000
_INTERNAL_PROMPT_PREFIXES = (
    "[System:",
    "[IMPORTANT: Background process ",
    "[OUT-OF-BAND USER MESSAGE",
    "[Your active task list was preserved across context compression]",
    "[PRIOR CONTEXT — for reference only; not a new message]",
    "Continue from the compressed conversation context above. This marker exists because ",
    "You've reached the maximum number of tool-calling iterations allowed.",
    "Your previous turn indicated a tool call but none was included.",
    "You just executed tool calls but returned an empty response.",
)


def _check_session(db, session_id, project, scope_check):
    session = db.execute(
        """SELECT source, created_source, cwd, parent_session_id, hidden, git_metadata_generation
           FROM sessions WHERE id = ?""",
        (session_id,),
    ).fetchone()
    if session is None:
        raise ValueError("Selected Hermes session was not found in this profile")
    if (session["source"] not in _LOCAL_SOURCES or
            session["created_source"] not in _LOCAL_SOURCES | {None} or
            session["parent_session_id"] is not None or session["hidden"] != 0):
        raise ValueError("Select a local, top-level Hermes session")
    # Hermes stores the current cwd, without a per-message record of older cwd
    # values. A second generation can supersede the first directory assignment.
    generations = (0,) if session["source"] == "oneshot" else (0, 1)
    if session["git_metadata_generation"] not in generations:
        raise ValueError("Cannot establish a stable working directory for this Hermes session")
    try:
        checked_cwd(session["cwd"], project, scope_check)
    except (OSError, RuntimeError):
        raise ValueError("Cannot resolve the recorded Hermes working directory") from None
    return session["source"]


def _message_index(db, session_id, include_owner_input):
    # Project structural data only. Keep intermediate text, tool arguments,
    # tool results and reasoning out of the reader entirely.
    rows = db.execute(
        """SELECT m.id, substr(m.role, 1, 16) AS role, m.active, m.compacted, m._compressed_summary,
                  m.display_kind IS NOT NULL AS display_only,
                  CASE WHEN length(CAST(m.message_uid AS BLOB)) <= 128 THEN m.message_uid END AS message_uid,
                  substr(m.finish_reason, 1, 24) AS finish_reason,
                  CASE WHEN length(CAST(m.tool_call_id AS BLOB)) <= 128 THEN m.tool_call_id END AS tool_call_id,
                  m.absorbed_message_uids IS NOT NULL AS merged,
                  a.seq AS admission_seq, (a.status = 'terminal' AND a.outcome = 'completed') AS done,
                  CASE WHEN typeof(content) = 'text' THEN length(CAST(content AS BLOB)) END AS size,
                  CASE
                    WHEN tool_calls IS NULL THEN '[]'
                    WHEN length(CAST(tool_calls AS BLOB)) <= 262144 AND json_valid(tool_calls) THEN
                      CASE WHEN json_type(tool_calls) = 'array' AND json_array_length(tool_calls) <= 64
                        THEN (SELECT json_group_array(
                          CASE WHEN type = 'object' THEN
                            CASE WHEN json_type(value, '$.id') = 'text'
                              AND length(CAST(json_extract(value, '$.id') AS BLOB)) <= 128
                            THEN json_extract(value, '$.id') END
                          END
                        ) FROM json_each(tool_calls))
                      END
                  END AS call_ids
             FROM messages m
             LEFT JOIN session_admissions a ON a.admission_id = m.platform_message_id
                                           AND a.target_session_id = m.session_id
            WHERE m.session_id = ? AND (m.active = 1 OR (? AND m.role = 'user'))
            ORDER BY COALESCE(m.display_order, m.id), m.id LIMIT ?""",
        (session_id, include_owner_input, _MAX_ROWS + 1),
    ).fetchall()
    if len(rows) > _MAX_ROWS:
        raise ValueError("Selected Hermes session exceeds the bounded message index")
    return rows


def _has_text(row):
    return row["size"] is not None and 0 < row["size"] <= _MAX_MESSAGE_BYTES


def _normal_row(row):
    return row["compacted"] == 0 and row["_compressed_summary"] == 0 and not row["display_only"]


def _stable_message(row, ids):
    uid = row["message_uid"]
    return native_id(uid) and not uid.isdecimal() and ids[uid] == 1 and not row["merged"]


def _final_reply(user, replies, ids, require_admission):
    if not (_normal_row(user) and _stable_message(user, ids) and _has_text(user) and replies):
        return None
    if (require_admission or user["admission_seq"] is not None) and user["done"] != 1:
        return None
    final = replies[-1]
    if (final["role"] != "assistant" or final["finish_reason"] not in _FINAL_REASONS or
            final["call_ids"] != "[]" or not _stable_message(final, ids) or not _has_text(final)):
        return None
    pending = set()
    seen = set()
    for row in replies:
        if not _normal_row(row):
            return None
        if row["role"] == "assistant":
            if pending or row["call_ids"] is None:
                return None
            calls = json.loads(row["call_ids"])
            for call in calls:
                if not native_id(call) or call in seen:
                    return None
                seen.add(call)
                pending.add(call)
            if row is not final and not calls:
                return None
        elif row["role"] == "tool" and row["tool_call_id"] in pending:
            pending.remove(row["tool_call_id"])
        else:
            return None
    return final


def _active_turns(rows, ids, require_admission):
    user, replies = None, []
    for row in rows:
        if row["active"] != 1:
            continue
        if row["role"] == "user":
            if user is not None:
                yield user, _final_reply(user, replies, ids, require_admission)
            user, replies = row, []
        elif user is not None:
            replies.append(row)
    if user is not None:
        yield user, _final_reply(user, replies, ids, require_admission)


def _selected_turns(turns, targets):
    if not targets:
        return [pair for pair in turns if pair[1] is not None]
    selected = {}
    previous = None
    for user, final in turns:
        if user["message_uid"] in targets:
            if previous is not None:
                selected[previous[0]["id"]] = previous
            if final is not None:
                selected[user["id"]] = (user, final)
        if final is not None:
            previous = (user, final)
    return list(selected.values())


def _read_text(db, session_id, selected_rows, remaining_bytes):
    size = sum(row["size"] for row in selected_rows.values())
    if size > remaining_bytes:
        raise ValueError("Selected Hermes turns exceed the bounded text read")
    content = {}
    ids = list(selected_rows)
    for start in range(0, len(ids), 200):
        batch = ids[start:start + 200]
        placeholders = ",".join("?" for _ in batch)
        content.update(db.execute(
            f"SELECT id, content FROM messages WHERE session_id = ? AND id IN ({placeholders})",
            (session_id, *batch),
        ))
    return content, size


def _plain_text(value):
    if (not isinstance(value, str) or not value.strip() or "\x00" in value or
            "[screenshot" in value or "[audio omitted:" in value or
            "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]" in value or
            "END OF CONTEXT SUMMARY — respond to the message below" in value):
        return None
    return value


def _owner_text(value):
    text = _plain_text(value)
    if text is None or text.lstrip().startswith(_INTERNAL_PROMPT_PREFIXES):
        return None
    return text


def _read_session(db, session_id, source, targets, max_turns, include_owner_input, remaining_bytes):
    rows = _message_index(db, session_id, include_owner_input)
    ids = Counter(row["message_uid"] for row in rows)
    turns = list(_active_turns(rows, ids, require_admission=source == "oneshot"))
    matched = {user["message_uid"] for user, _ in turns if _stable_message(user, ids)} & targets
    selected = _selected_turns(turns, matched) if matched or not targets else []
    if len(selected) > max_turns:
        raise ValueError("Selected Hermes turns exceed max_turns")

    owner_tail = []
    finished_users = {user["id"] for user, final in turns if final is not None}
    if include_owner_input and (matched or not targets):
        # Display order defines the dialogue. If two native orderings
        # disagree, neither can prove the latest owner consent.
        users = [row for row in rows if row["role"] == "user"]
        admissions = [row["admission_seq"] for row in users if row["admission_seq"] is not None]
        if (any(a["id"] >= b["id"] for a, b in zip(users, users[1:]))
                or any(a >= b for a, b in zip(admissions, admissions[1:]))):
            raise ValueError("Cannot establish a consistent native Hermes owner input order")
        start = min((i for i, user in enumerate(users) if user["message_uid"] in matched), default=0)
        owner_tail = users[start:]
        if len(owner_tail) > max_turns:
            raise ValueError("Selected Hermes owner-input tail exceeds max_turns")
        if any(not native_id(row["message_uid"]) or row["message_uid"].isdecimal() or
               ids[row["message_uid"]] != 1 for row in owner_tail):
            raise ValueError("Cannot establish native IDs for the Hermes owner-input tail")
        # A queued or cancelled submission can lack a durable user row. It
        # cannot safely supply text or be assigned an invented native turn ID.
        first_admission = min(
            (row["admission_seq"] for row in owner_tail if row["admission_seq"] is not None), default=0,
        )
        if db.execute(
            """SELECT 1 FROM session_admissions a
                WHERE a.target_session_id = ? AND a.seq >= ?
                  AND NOT EXISTS (
                    SELECT 1 FROM messages m WHERE m.session_id = a.target_session_id
                         AND m.platform_message_id = a.admission_id AND m.role = 'user'
                  ) LIMIT 1""",
            (session_id, first_admission),
        ).fetchone():
            raise ValueError("Cannot establish a complete native Hermes owner-input tail")
    selected_rows = {row["id"]: row for pair in selected for row in pair}
    selected_rows.update((row["id"], row) for row in owner_tail if row["id"] in finished_users)
    text, size = _read_text(db, session_id, selected_rows, remaining_bytes)

    result = {"session": session_id, "turns": []}
    for user, final in selected:
        prompt = _owner_text(text[user["id"]])
        answer = _plain_text(text[final["id"]])
        if prompt is not None and answer is not None:
            result["turns"].append({"id": user["message_uid"], "user": prompt, "assistant": answer,
                                    "assistant_uid": final["message_uid"]})
    if include_owner_input:
        result["owner_inputs"] = [
            {"turn": row["message_uid"], "text": _owner_text(text.get(row["id"]))}
            for row in owner_tail
        ]
    return result, matched, size


def read_hermes_history(project: Path, session_ids: list[str], settings: dict, *, turn_ids=(),
                        scope_check=None, include_owner_input=False) -> list[dict]:
    """Return local completed Hermes turns identified by their native user message UIDs."""
    targets = validated_selection(session_ids, turn_ids, settings)
    if type(include_owner_input) is not bool:
        raise ValueError("include_owner_input must be a boolean")
    max_turns = min(settings.get("max_turns", 500), 2000)
    results = []
    matched_targets = set()
    remaining = _MAX_READ_BYTES
    try:
        with open_history_db(settings.get("profile"), "state.db") as db:
            sources = [_check_session(db, session_id, project, scope_check) for session_id in session_ids]
            for session_id, source in zip(session_ids, sources):
                result, matched, size = _read_session(
                    db, session_id, source, targets, max_turns, include_owner_input, remaining,
                )
                if matched & matched_targets:
                    raise ValueError("Selected native Hermes turn IDs are ambiguous across sessions")
                matched_targets.update(matched)
                remaining -= size
                results.append(result)
    except (OSError, sqlite3.Error):
        raise RuntimeError("Cannot read the selected Hermes profile database") from None
    if targets - matched_targets:
        raise ValueError("Hermes history did not contain every selected native turn ID")
    return results
