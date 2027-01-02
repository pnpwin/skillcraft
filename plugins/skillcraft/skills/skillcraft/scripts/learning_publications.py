"""Durable, state-scoped history of successfully published SkillCraft skills."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import time
from typing import Callable, Collection
import hashlib

from scripts import learning_promotion


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=True).relative_to(root.resolve(strict=True))
        return True
    except (OSError, ValueError):
        return False


def _snapshot(state_dir: Path, source: Path, expected_hash: str,
              expected_modes: str | None, *, name: str | None = None,
              recheck: Callable[[], None] | None = None) -> Path:
    """Keep a verified immutable-by-convention tree below the SkillCraft state."""
    state = Path(state_dir).absolute()
    if state.is_symlink() or source.is_symlink() or not source.is_dir():
        raise ValueError("publication_snapshot_invalid")
    if learning_promotion._tree_hash(source, recheck=recheck) != expected_hash:
        raise ValueError("publication_snapshot_hash_mismatch")
    if recheck is not None:
        recheck()
    modes = learning_promotion.tree_modes(source)
    if expected_modes is not None and modes != expected_modes:
        raise ValueError("publication_snapshot_mode_mismatch")
    root = state / "publications" / "snapshots"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink() or not _inside(root, state):
        raise ValueError("publication_snapshot_scope_mismatch")
    snapshot_name = name or source.name
    bundle = root / f"{expected_hash}-{modes}-{snapshot_name}"
    destination = bundle / snapshot_name
    if bundle.exists() or bundle.is_symlink():
        if (bundle.is_symlink() or not bundle.is_dir() or destination.is_symlink()
                or not destination.is_dir()
                or not learning_promotion._matches_tree(destination, expected_hash, modes, recheck=recheck)):
            raise ValueError("publication_snapshot_collision")
        return destination.resolve(strict=True)
    def copy_file(src, dst):
        if recheck is not None:
            recheck()
        return shutil.copy2(src, dst)

    temporary = Path(tempfile.mkdtemp(prefix=".publication-", dir=root))
    shutil.rmtree(temporary)
    try:
        copy = temporary / snapshot_name
        shutil.copytree(source, copy, symlinks=False, copy_function=copy_file)
        if not learning_promotion._matches_tree(copy, expected_hash, modes, recheck=recheck):
            raise ValueError("publication_snapshot_copy_mismatch")
        if recheck is not None:
            recheck()
        try:
            os.rename(temporary, bundle)
        except FileExistsError:
            if not learning_promotion._matches_tree(destination, expected_hash, modes, recheck=recheck):
                raise ValueError("publication_snapshot_collision")
        return destination.resolve(strict=True)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)


def _trusted_before_path(state_dir: Path, candidate_id: str, promotion: dict,
                         before_hash: str | None, *, recheck: Callable[[], None] | None = None) -> str | None:
    if not before_hash:
        return None
    state = Path(state_dir).absolute().resolve()
    expected_root = state / "promotion" / candidate_id
    backup_value = promotion.get("backup")
    candidates = [Path(backup_value)] if isinstance(backup_value, str) and backup_value else []
    snapshots = expected_root / "snapshots"
    if snapshots.is_dir() and not snapshots.is_symlink():
        candidates.extend(sorted(snapshots.glob(f"before-{before_hash}-*")))
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(expected_root.resolve(strict=True))
            if resolved.is_symlink() or not resolved.is_dir():
                continue
            if learning_promotion._tree_hash(resolved, recheck=recheck) == before_hash:
                expected_modes = promotion.get("before_modes")
                if expected_modes is None or learning_promotion.tree_modes(resolved) == expected_modes:
                    return str(resolved)
        except (OSError, ValueError):
            continue
    return None


def record_publication(state_dir: Path, record: dict, *, origin: str) -> dict:
    """Attach one successful publication event to its candidate record."""
    if not isinstance(origin, str) or not origin.strip():
        raise ValueError("publication_origin_required")
    candidate_id = str(record.get("id", ""))
    target = Path(record.get("target_path", ""))
    promotion = record.get("promotion") or {}
    after_hash = promotion.get("after_hash") or record.get("candidate_hash")
    before_hash = promotion.get("before_hash")
    if not candidate_id or not target.is_dir() or target.is_symlink():
        raise ValueError("publication_target_missing")
    if learning_promotion._tree_hash(target) != after_hash:
        raise ValueError("publication_target_hash_mismatch")
    after_modes = promotion.get("after_modes") or record.get("candidate_modes")
    after_path = _snapshot(state_dir, target, after_hash, after_modes)
    before_path = _trusted_before_path(Path(state_dir), candidate_id, promotion, before_hash)
    if before_path is not None:
        before_source = Path(before_path)
        before_modes = promotion.get("before_modes") or learning_promotion.tree_modes(before_source)
        before_path = str(_snapshot(Path(state_dir), before_source, before_hash, before_modes,
                                    name=record["name"]))
    event_id = f"{candidate_id}:{after_hash}"
    event = {
        "event_id": event_id,
        "name": record["name"],
        "before_hash": before_hash,
        "before_path": before_path,
        "after_hash": after_hash,
        "after_path": str(after_path),
        "origin": origin,
        "created_at": float(promotion.get("timestamp") or record.get("updated_at") or time.time()),
        "active": True,
    }
    existing = record.get("publication")
    if isinstance(existing, dict) and existing.get("event_id") == event_id:
        event["created_at"] = existing.get("created_at") or event["created_at"]
        if "confirmed_at" in existing:
            event["confirmed_at"] = existing["confirmed_at"]
    else:
        # The intent precedes the directory exchange. Only now have we
        # observed the installed tree and saved its snapshot.
        event["confirmed_at"] = time.time()
    record["publication"] = event
    return event


def lesson_origin(*, basic: bool) -> str:
    """Keep the original labels shared by Reflect and publication history."""
    return "early" if basic else "strict"


def has_automatic_origin(record: dict) -> bool:
    """Identify an automatic exchange, independently of catalog and snapshot checks."""
    event = record.get("publication")
    promotion = record.get("promotion")
    status = record.get("status")
    if (not isinstance(event, dict) or not isinstance(promotion, dict)
            or promotion.get("manual_adoption", False) is not False
            or status not in ("applied_checked", "applied_verified")):
        return False
    # Manual apply can preserve an explicit origin but removes the exchange
    # identity. A later revision can legitimately replace that directory.
    identity = promotion.get("directory_identity")
    return (isinstance(identity, dict)
            and type(identity.get("device")) is int and type(identity.get("inode")) is int
            and event.get("origin") in ("scheduled", "periodic", "reflect",
                                        lesson_origin(basic=status == "applied_checked")))


def _catalog_matches(catalog, after):
    return (isinstance(catalog, dict) and catalog.get("verified") is True
            and catalog.get("target_hash") == after)


def _confirmed(record, event, candidate_id, targets):
    """Only explicit, finished publications can start a prospective comparison."""
    target, name = record.get("target_path"), record.get("name")
    return (isinstance(target, str) and name and targets.get(target) == name
            and record.get("status") in ("applied_verified", "applied_checked")
            and _catalog_matches(record.get("catalog"), record.get("candidate_hash"))
            and _matches_publication(record, event, candidate_id))


def _matches_publication(record, event, candidate_id):
    promotion = record.get("promotion")
    target, name = record.get("target_path"), record.get("name")
    after, before = record.get("candidate_hash"), record.get("source_hash")
    return (record.get("id") == candidate_id
            and isinstance(event, dict) and event.get("active") is True
            and event.get("name") == name and event.get("event_id") == f"{candidate_id}:{after}"
            and isinstance(promotion, dict) and promotion.get("pending", False) is False
            and promotion.get("after_hash") == event.get("after_hash") == after
            and promotion.get("before_hash") == event.get("before_hash") == before
            and ((record.get("kind") == "new" and before is None and not event.get("before_path"))
                 or (record.get("kind") == "revision" and before and before != after
                     and record.get("source_path") == target)))


def publication_window_ms(record):
    """Bounds of the exchange for observation only. Never authorize a follow-up."""
    rollback = record.get("rollback")
    if record.get("status") == "rolled_back" and isinstance(rollback, dict):
        stamp = rollback.get("timestamp")
        if (rollback.get("source") == record.get("target_path") == record.get("source_path")
                and rollback.get("before_hash") == record.get("candidate_hash")
                and rollback.get("after_hash") == record.get("source_hash")
                and type(stamp) in (float, int) and 0 < stamp < 2**53):
            return int(stamp * 1000), None
        return None
    event = record.get("publication")
    catalog = record.get("catalog")
    if not (_catalog_matches(catalog, record.get("candidate_hash"))
            or (record.get("status") == "applied_verified"
                and catalog == {"verified": False, "reason": "native_catalog_probe_unavailable"})):
        return None
    if not _matches_publication(record, event, record.get("id")):
        return None
    promotion = record["promotion"]
    stamp = promotion.get("timestamp")
    if (promotion.get("source") != record.get("target_path")
            or type(stamp) not in (float, int) or not 0 < stamp < 2**53
            or stamp != event.get("created_at")):
        return None
    if "confirmed_at" not in event:
        return int(stamp * 1000), None
    end = event["confirmed_at"]
    if type(end) not in (float, int) or not stamp <= end < 2**53:
        return None
    return int(stamp * 1000), int(end * 1000)


def list_pending_publications(state_dir: Path, *, exclude_event_ids: Collection[str] = (),
                              recheck: Callable[[], None] | None = None,
                              verified_targets: dict[str, str] | None = None,
                              observe: Callable[[Path], None] | None = None) -> list[dict]:
    """Group active events. Prospective sampling requires existing, catalog-verified snapshots."""
    def matches(path, version, modes=None):
        if observe:
            observe(path)
        return learning_promotion._matches_tree(path, version, modes, recheck=recheck)

    state = Path(state_dir).expanduser().absolute()
    if state.is_symlink():
        raise ValueError("publication_state_symlink")
    candidates = state / "candidates"
    if candidates.exists() and (candidates.is_symlink() or not candidates.is_dir()):
        raise ValueError("publication_candidates_invalid")
    excluded = set(exclude_event_ids)
    grouped: dict[str, list[dict]] = {}
    entries = sorted(candidates.iterdir()) if candidates.exists() else ()
    for entry in entries:
        if recheck is not None:
            recheck()
        if entry.is_symlink() or not entry.is_dir():
            continue
        record_path = entry / "candidate.json"
        if record_path.is_symlink() or not record_path.is_file():
            continue
        if observe:
            observe(record_path)
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict) or not str(record.get("status", "")).startswith("applied_"):
            continue
        if recheck is not None:
            recheck()
        event = record.get("publication")
        if verified_targets is not None and not _confirmed(record, event, entry.name, verified_targets):
            continue
        if (not isinstance(event, dict)
                and str(record.get("status", "")).startswith("applied_")
                and isinstance(record.get("promotion"), dict)):
            # Recover a successful publication written by a version predating
            # the event field. The staged candidate itself is state-scoped.
            promotion = record["promotion"]
            after_hash = promotion.get("after_hash") or record.get("candidate_hash")
            candidate_path = Path(record.get("candidate_path", ""))
            if (after_hash and candidate_path.is_dir() and not candidate_path.is_symlink()
                    and _inside(candidate_path, state)
                    and learning_promotion._matches_tree(
                        candidate_path, after_hash, record.get("candidate_modes"), recheck=recheck)):
                after_path = _snapshot(state, candidate_path, after_hash,
                                       record.get("candidate_modes"), name=record.get("name"), recheck=recheck)
                before_hash = promotion.get("before_hash")
                before_path = _trusted_before_path(
                    state, str(record.get("id", "")), promotion, before_hash, recheck=recheck)
                if before_path:
                    before_path = str(_snapshot(
                        state, Path(before_path), before_hash,
                        promotion.get("before_modes") or learning_promotion.tree_modes(Path(before_path)),
                        name=record.get("name"), recheck=recheck))
                status = str(record.get("status", ""))
                event = {
                    "event_id": f"{record.get('id')}:{after_hash}",
                    "name": record.get("name"),
                    "before_hash": before_hash,
                    "before_path": before_path,
                    "after_hash": after_hash,
                    "after_path": str(after_path),
                    "origin": "manual" if "manual" in status else "scheduled",
                    "created_at": float(promotion.get("timestamp") or record_path.stat().st_mtime),
                    "active": True,
                }
        if not isinstance(event, dict) or not event.get("active", True) or event.get("event_id") in excluded:
            continue
        target = Path(record.get("target_path", ""))
        try:
            canonical_target = str(target.resolve(strict=True))
        except OSError:
            continue
        if target.is_symlink() or not target.is_dir():
            continue
        expected_after = event.get("after_hash")
        if not expected_after:
            continue
        after_path = Path(event.get("after_path", ""))
        if not after_path.is_dir() or after_path.is_symlink() or not _inside(after_path, state):
            continue
        if verified_targets is not None and not _inside(after_path, state / "publications" / "snapshots"):
            continue
        if not matches(after_path, expected_after):
            continue
        before_path = event.get("before_path")
        if before_path:
            before = Path(before_path)
            if not before.is_dir() or before.is_symlink() or not _inside(before, state):
                before_path = None
            elif verified_targets is not None and not _inside(before, state / "publications" / "snapshots"):
                before_path = None
            elif event.get("before_hash") and not matches(before, event["before_hash"]):
                before_path = None
        if verified_targets is not None and event.get("before_hash") and not before_path:
            continue
        visible = {key: event.get(key) for key in (
            "event_id", "name", "before_hash", "after_hash", "origin", "created_at")}
        visible["before_path"] = before_path
        visible["after_path"] = str(after_path.resolve(strict=True))
        grouped.setdefault(canonical_target, []).append(visible)

    # Older scheduled/worker revisions promote directly and are evidenced by
    # their durable report plus the snapshots made by learning_promotion.
    revision_root = state / "revisions"
    if revision_root.is_dir() and not revision_root.is_symlink():
        for report_path in sorted(revision_root.rglob("report.json")):
            if recheck is not None:
                recheck()
            if report_path.is_symlink() or not report_path.is_file():
                continue
            if observe:
                observe(report_path)
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(report, dict):
                continue
            promotion = report.get("promotion")
            if report.get("status") != "applied" or not isinstance(promotion, dict):
                continue
            if recheck is not None:
                recheck()
            target = Path(promotion.get("source", ""))
            after_hash = promotion.get("after_hash")
            if verified_targets is not None:
                catalogs = report.get("catalogs")
                if (verified_targets.get(str(target)) != (report.get("skill") or target.name)
                        or not isinstance(catalogs, dict) or not catalogs
                        or not all(_catalog_matches(c, after_hash) for c in catalogs.values())
                        or promotion.get("pending") or not promotion.get("before_hash")
                        or promotion["before_hash"] == after_hash):
                    continue
            after_path_value = promotion.get("candidate_snapshot")
            if not target.is_absolute() or not after_hash or not after_path_value:
                continue
            try:
                canonical_target = target.resolve(strict=True)
            except OSError:
                continue
            if target.is_symlink() or not canonical_target.is_dir():
                continue
            after_path = Path(after_path_value)
            if verified_targets is not None and not _inside(after_path, state / "snapshots"):
                continue
            if (after_path.is_symlink() or not after_path.is_dir() or not _inside(after_path, state)
                    or not matches(after_path, after_hash, promotion.get("after_modes"))):
                continue
            if verified_targets is None:
                after_path = _snapshot(state, after_path, after_hash, promotion.get("after_modes"),
                                       name=report.get("skill") or target.name, recheck=recheck)
            relative = report_path.relative_to(state).as_posix()
            event_id = "legacy:" + hashlib.sha256(f"{relative}\0{after_hash}".encode()).hexdigest()
            if event_id in excluded:
                continue
            # Legacy backups are state-scoped under the revisions tree.
            before_path = None
            backup_value = promotion.get("backup")
            if backup_value:
                backup = Path(backup_value)
                try:
                    resolved_backup = backup.resolve(strict=True)
                    resolved_backup.relative_to(state.resolve(strict=True))
                    if verified_targets is not None and not _inside(backup, state / "snapshots"):
                        continue
                    if (not backup.is_symlink() and backup.is_dir()
                            and matches(backup, promotion.get("before_hash"))
                            and learning_promotion.tree_modes(backup) == promotion.get("before_modes")):
                        before_path = str(resolved_backup if verified_targets is not None else
                                          _snapshot(state, backup, promotion["before_hash"],
                                                    promotion.get("before_modes"),
                                                    name=report.get("skill") or target.name, recheck=recheck))
                except (OSError, ValueError):
                    pass
            if verified_targets is not None and not before_path:
                continue
            visible = {
                "event_id": event_id,
                "name": report.get("skill") or target.name,
                "before_hash": promotion.get("before_hash"),
                "before_path": before_path,
                "after_hash": after_hash,
                "after_path": str(after_path.resolve(strict=True)),
                "origin": "scheduled" if report.get("scheduled") else report.get("origin", "early"),
                "created_at": float(promotion.get("timestamp") or report_path.stat().st_mtime),
            }
            grouped.setdefault(str(canonical_target), []).append(visible)

    result = []
    for target, events in sorted(grouped.items()):
        events.sort(key=lambda event: (event.get("created_at") or 0, event["event_id"]))
        current = Path(target)
        if (current.is_symlink() or not current.is_dir()
                or not events or not matches(current, events[-1]["after_hash"])):
            continue
        result.append({"target": target, "events": events})
    return result
