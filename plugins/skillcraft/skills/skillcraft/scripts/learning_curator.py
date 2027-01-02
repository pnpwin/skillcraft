"""Deterministic inventory and explicit maintenance for local learned skills.

The curator never invokes a model and never archives as part of ``report``.
Archive and restore operate on complete, locally managed package directories.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid
from contextlib import ExitStack, closing, contextmanager, nullcontext


SKILL_ROOTS = (".agents/skills", ".codex/skills", ".hermes/skills",
               ".opencode/skills", "opencode/skills", ".config/opencode/skills")
ARCHIVE_SCHEMA = 1
APPLIED = {"applied_verified", "applied_checked", "applied_manual", "applied_manual_unverified"}
TOKEN = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", re.I)


def _root(path: Path) -> Path:
    path = Path(path).expanduser().absolute()
    if path.is_symlink() or not path.is_dir():
        raise ValueError("curator_root_invalid: expected a real directory")
    return path.resolve(strict=True)


def _inside_no_links(root: Path, path: Path, *, exists: bool = True) -> Path:
    """Resolve a root-relative path while rejecting symlinked components."""
    path = Path(path)
    if path.is_absolute():
        try:
            path = path.relative_to(root)
        except ValueError as exc:
            raise ValueError("curator_path_outside_root") from exc
    if not path.parts or ".." in path.parts or "." in path.parts:
        raise ValueError("curator_path_invalid")
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("curator_symlink_denied")
    if exists and not current.exists():
        raise ValueError("curator_path_missing")
    if exists:
        try:
            current.resolve(strict=True).relative_to(root)
        except (OSError, ValueError) as exc:
            raise ValueError("curator_path_outside_root") from exc
    return current


def _state(root: Path) -> Path:
    # Project-local state makes archive and restore independent of profile globals.
    base = _inside_no_links(root, Path(".skillcraft"), exists=False)
    if base.exists() and not base.is_dir():
        raise ValueError("curator_state_invalid")
    state = base / "curator"
    if state.is_symlink() or (state.exists() and not state.is_dir()):
        raise ValueError("curator_state_invalid")
    return state


def _safe_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
        raise ValueError("curator_id_invalid")
    return value


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("curator_state_symlink")
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_json(path: Path, default: dict) -> dict:
    if path.is_symlink():
        raise ValueError("curator_state_symlink")
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("curator_state_invalid") from exc
    if not isinstance(result, dict):
        raise ValueError("curator_state_invalid")
    return result


def _manifest(root: Path) -> tuple[Path, dict]:
    path = _state(root) / "curator.json"
    data = _read_json(path, {"schema": ARCHIVE_SCHEMA, "pins": {}, "archives": {}})
    if data.get("schema") != ARCHIVE_SCHEMA or not isinstance(data.get("pins"), dict) \
            or not isinstance(data.get("archives"), dict):
        raise ValueError("curator_state_invalid")
    return path, data


def archived_skill_source(root: Path, name: str, source: str) -> bool:
    """Recognize a missing explicit source only when Curator still holds its package."""
    _, data = _manifest(root)
    for archive_id, entry in data['archives'].items():
        if (not isinstance(entry, dict) or entry.get('name') != name or entry.get('source') != source
                or entry.get('status') not in {'archived', 'prepared'}):
            continue
        relative = Path('.skillcraft/curator/archives') / _safe_id(archive_id) / name
        if entry.get('archived_path') == relative.as_posix():
            archive = _inside_no_links(root, relative, exists=False)
            if archive.is_dir():
                return True
    return False


@contextmanager
def _mutation_lock(root: Path, *, source: Path | None = None):
    """Serialize curator metadata changes and package moves for this root."""
    import fcntl

    lock_path = _state(root) / ".curator.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if lock_path.parent.is_symlink() or lock_path.is_symlink():
        raise ValueError("curator_state_symlink")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        # Also exclude automatic swaps between hashing a package and moving it.
        with ExitStack() as locks:
            for scope in _revision_roots(root, source) if source is not None else (root,):
                locks.enter_context(_pin_lock(scope, wait=True))
            yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@contextmanager
def _pin_lock(root: Path, *, wait: bool):
    """Serialize Curator mutations and exchanges without writing into a linked owner project."""
    import fcntl

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Curator is busy. Retry the automatic revision later.") from error
        yield
    finally:
        os.close(fd)


def _revision_roots(root: Path | None, source: Path) -> list[Path]:
    """Include the native owner even when an alias or a parent selected the package."""
    roots = {_root(root)} if root is not None else set()
    # Local discovery allows one nested category only for Hermes.
    for layout in SKILL_ROOTS:
        if source.parent.match(layout):
            roots.add(source.parents[len(Path(layout).parts)])
    if source.parent.parent.match('.hermes/skills'):
        roots.add(source.parents[3])
    return sorted(roots)


def pinned_source(root: Path | None, source: Path) -> bool:
    """A Curator pin protects one local path, independent of discovery settings."""
    for scope in _revision_roots(root, source):
        _, manifest = _manifest(scope)
        if source.relative_to(scope).as_posix() in manifest['pins'].values():
            return True
    return False


@contextmanager
def automatic_revision(root: Path | None, source: Path):
    # Never wait while holding publication locks at the final exchange.
    with ExitStack() as locks:
        for scope in _revision_roots(root, source):
            locks.enter_context(_pin_lock(scope, wait=False))
        if pinned_source(root, source):
            raise ValueError("A pinned skill cannot be replaced automatically")
        yield


def _rename_noreplace(source: Path, destination: Path) -> None:
    """Use the same platform-specific exclusive rename as candidate publication."""
    from scripts.learning_candidates import _rename_noreplace as candidate_rename_noreplace

    candidate_rename_noreplace(source, destination)


def _candidate_state(root: Path, state_dir: Path | None) -> Path | None:
    if state_dir is not None:
        return Path(state_dir)
    try:
        from scripts import learning
        candidate_state = Path(learning.learning_state(root))
        return candidate_state if candidate_state.exists() else None
    except (ImportError, OSError, TypeError, ValueError):
        return None


def _learning_config(root: Path) -> dict | None:
    """Read project learning preferences without requiring an enrollment marker."""
    try:
        from scripts import learning
        return learning.config_for(root, enrolling=True)
    except (ImportError, OSError, TypeError, ValueError):
        return None


def _archive_protection_policy(root: Path) -> dict:
    from scripts.learning import read_learning_config
    from scripts.learning_defaults import preferences

    snapshot = read_learning_config(root)
    return json.loads(snapshot[0]) if snapshot is not None else preferences()


def _protected_from_archive(policy: dict, skill: str) -> bool:
    from scripts.learning import archive_protection

    defaults = policy.get('defaults', {})
    overrides = policy.get('skills', {}).get(skill, {})
    return archive_protection({**defaults, **overrides})


def _local_inventory(root: Path) -> dict[str, list[str]]:
    """Return full local discovery, excluding plugin-owned, repository, and linked paths."""
    from scripts.learning_selection import discover_local_skills

    config = _learning_config(root)
    scope = config.get("scope", "project") if config else "project"
    hermes_home = config.get("hermes_skill_home") if config else None
    return discover_local_skills(root, scope=scope, linked_skill_roots=(), hermes_home=hermes_home)


def _authorized_inventory(root: Path, inventory: dict[str, list[str]]) -> dict[str, list[str]]:
    """Keep mutations restricted to configured Learning sources when configured."""
    config = _learning_config(root)
    if not config:
        return inventory
    authorized = {}
    for name, settings in config.get("skills", {}).items():
        source = settings.get("source") if isinstance(settings, dict) else None
        if isinstance(source, str) and source in inventory.get(name, []):
            authorized[name] = [source]
    return authorized


def _automatic_publication(item, state, path, live_hash, *, current=None):
    """Distinguish a verified automatic exchange from manual or incomplete provenance."""
    from scripts.learning_promotion import _matches_tree, directory_identity
    from scripts.learning_publications import has_automatic_origin, publication_window_ms

    event = item.get('publication') or {}
    catalog = item.get('catalog') or {}
    version = item.get('candidate_hash')
    if (not has_automatic_origin(item)
            or not isinstance(catalog, dict) or catalog.get('verified') is not True
            or catalog.get('target_path') != path or catalog.get('loaded_path') != path
            or catalog.get('loaded_hash') != version):
        return None, False
    window = publication_window_ms(item)
    if not window or window[1] is None:
        return None, False
    snapshot = event.get('after_path')
    matches = False
    if live_hash == version and isinstance(snapshot, str) and Path(snapshot).is_absolute():
        # A rename retains the installed directory, a copy does not. Older
        # publications still supply the timeline after a legitimate revision.
        live = Path(path) if current is None else current
        try:
            snapshots = _inside_no_links(_root(state), Path('publications') / 'snapshots')
            saved = _inside_no_links(snapshots, Path(snapshot))
            matches = (directory_identity(live) == item['promotion']['directory_identity']
                       and saved.is_dir() and _matches_tree(saved, version, item.get('candidate_modes')))
        except (OSError, ValueError, RuntimeError):
            pass
    return window[1], matches


def _candidate_provenance(root: Path, state_dir: Path | None, *, moved=None) -> list[dict]:
    if state_dir is None:
        try:
            from scripts import learning
            state_dir = learning.learning_state(root)
        except (ImportError, OSError, TypeError, ValueError):
            return []
    candidates_root = Path(state_dir) / "candidates"
    if candidates_root.is_symlink() or not candidates_root.is_dir():
        return []
    records = []
    try:
        children = sorted(candidates_root.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        record_path = child / "candidate.json"
        if record_path.is_symlink() or not record_path.is_file():
            continue
        try:
            item = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(item, dict) or item.get("id") != child.name:
            continue
        target = item.get("target_path")
        source = item.get("promotion", {}).get("source") if isinstance(item.get("promotion"), dict) else None
        if not isinstance(target, str) or not isinstance(source, str):
            continue
        try:
            target_path = Path(target).resolve(strict=False)
            source_path = Path(source).resolve(strict=False)
            package = _inside_no_links(root, target_path, exists=False)
        except (OSError, RuntimeError, ValueError):
            continue
        if target_path != source_path or package.name != item.get("name"):
            continue
        # A prepared archive keeps its original publication identity. Only
        # the location to verify its current bytes changes during the move.
        if moved is not None and package != moved[0]:
            continue
        current = moved[1] if moved is not None else package
        expected_hash = item.get("candidate_hash")
        publication = item.get("publication") if isinstance(item.get("publication"), dict) else {}
        catalog = item.get("catalog") if isinstance(item.get("catalog"), dict) else {}
        try:
            from scripts.utils import tree_hash
            current_hash = tree_hash(current) if current.is_dir() and not current.is_symlink() else None
        except (OSError, ValueError, RuntimeError):
            current_hash = None
        confirmed_ms, snapshot_ok = _automatic_publication(
            item, Path(state_dir), str(package), current_hash, current=current)
        records.append({"candidate_id": child.name, "name": item["name"], "kind": item.get("kind"),
                        "automatic_confirmed_ms": confirmed_ms, "snapshot_verified": snapshot_ok,
                        "status": item.get("status"), "source": package.relative_to(root).as_posix(),
                        "applied": item.get("status") in APPLIED,
                        "created": bool(item.get("promotion", {}).get("created")),
                        "candidate_hash": item.get("candidate_hash"),
                        "source_hash": item.get("source_hash"),
                        "candidate_modes": item.get("candidate_modes"),
                        "publication_origin": publication.get("origin"),
                        "published_at": publication.get("created_at"),
                        "catalog_verified": catalog.get("verified") is True,
                        "created_at": item.get("created_at"),
                        "package_hash_matches": isinstance(expected_hash, str) and current_hash == expected_hash,
                        "revision_evidence": item.get("kind") == "revision"})
    return _mark_exact_lineage(records)


def _mark_exact_lineage(records: list[dict]) -> list[dict]:
    """Mark created packages whose current bytes follow an unbroken applied chain."""
    by_source = {}
    for item in records:
        by_source.setdefault(item["source"], []).append(item)
    for items in by_source.values():
        created = sorted((item for item in items if item["kind"] == "new" and item["created"]
                          and item["applied"] and isinstance(item["candidate_hash"], str)),
                         key=lambda item: (item["created_at"] if isinstance(item["created_at"], (int, float)) else 0,
                                           item["candidate_id"]))
        for item in items:
            item["lineage_eligible"] = False
            item["lineage_candidate_ids"] = []
        if not created:
            continue
        initial = created[0]
        head = initial["candidate_hash"]
        lineage = [initial["candidate_id"]]
        revisions = sorted((item for item in items if item["kind"] == "revision" and item["applied"]
                            and (not isinstance(item["created_at"], (int, float))
                                 or not isinstance(initial["created_at"], (int, float))
                                 or item["created_at"] >= initial["created_at"])),
                           key=lambda item: (item["created_at"] if isinstance(item["created_at"], (int, float)) else 0,
                                             item["candidate_id"]))
        exact = True
        for revision in revisions:
            if (not isinstance(revision["source_hash"], str) or revision["source_hash"] != head
                    or not isinstance(revision["candidate_hash"], str)):
                exact = False
                break
            head = revision["candidate_hash"]
            lineage.append(revision["candidate_id"])
        # Every applied creation/revision must be represented in the exact chain.
        if exact:
            exact = all(item["candidate_id"] in lineage for item in created)
        if exact and revisions:
            exact = all(item["candidate_id"] in lineage for item in revisions)
        if exact:
            exact = any(item["package_hash_matches"] for item in items
                        if item["candidate_id"] == lineage[-1])
        if exact:
            for item in items:
                item["lineage_eligible"] = True
                item["lineage_candidate_ids"] = lineage
    return records


def _usage(root: Path, state_dir: Path | None, inventory: dict[str, list[str]]) -> dict[tuple[str, str], dict]:
    """Count journal evidence only when its version matches the current tree hash."""
    if state_dir is None:
        try:
            from scripts import learning
            state_dir = learning.learning_state(root)
        except (ImportError, OSError, TypeError, ValueError):
            return {}
    db_path = Path(state_dir) / "journal.sqlite"
    if db_path.is_symlink() or not db_path.is_file():
        return {}
    import sqlite3
    from scripts.utils import tree_hash

    result = {}
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "evidence" not in tables:
                return result
            rows = db.execute("SELECT skill,version,kind,consumed,reproducible FROM evidence ORDER BY id").fetchall()
    except sqlite3.Error:
        return result
    for name, sources in inventory.items():
        for source in sources:
            try:
                version = tree_hash(_inside_no_links(root, Path(source)))
            except (OSError, ValueError):
                continue
            matching = [row for row in rows if row["skill"] == name and row["version"] == version]
            if matching:
                result[(name, source)] = {"version": version, "evidence_count": len(matching),
                    "consumed_count": sum(bool(row["consumed"]) for row in matching),
                    "reproducible_count": sum(bool(row["reproducible"]) for row in matching),
                    "verdicts": {kind: sum(row["kind"] == kind for row in matching)
                                 for kind in sorted({row["kind"] for row in matching})}}
    return result


def _revision_evidence(state_dir: Path | None,
                       versions: dict[tuple[str, str], str]) -> dict[tuple[str, str], list[dict]]:
    if state_dir is None:
        return {}
    db_path = Path(state_dir) / "journal.sqlite"
    if db_path.is_symlink() or not db_path.is_file():
        return {}
    import sqlite3

    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "revisions" not in tables:
                return {}
            rows = db.execute("SELECT id,skill,version,status FROM revisions ORDER BY id").fetchall()
    except sqlite3.Error:
        return {}
    result = {}
    for revision_id, name, version, status in rows:
        for key, current in versions.items():
            if key[0] == name and current == version:
                result.setdefault(key, []).append({"revision_id": revision_id,
                                                   "version": version, "status": status})
    return result


def _similarity(path_a: Path, path_b: Path) -> tuple[str | None, float]:
    try:
        text_a = (path_a / "SKILL.md").read_text(encoding="utf-8-sig")
        text_b = (path_b / "SKILL.md").read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None, 0.0
    tokens_a, tokens_b = set(TOKEN.findall(text_a.casefold())), set(TOKEN.findall(text_b.casefold()))
    if not tokens_a or not tokens_b:
        return None, 0.0
    score = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
    if tokens_a == tokens_b:
        return "normalized_content_match", 1.0
    if len(tokens_a | tokens_b) >= 20 and score >= 0.9:
        return "high_content_similarity", score
    return None, score


def _duplicates(root: Path, inventory: dict[str, list[str]]) -> list[dict]:
    entries = [(name, source, _inside_no_links(root, Path(source)))
               for name, sources in inventory.items() for source in sources]
    out = []
    for index, (name_a, source_a, path_a) in enumerate(entries):
        for name_b, source_b, path_b in entries[index + 1:]:
            if source_a == source_b:
                continue
            if name_a == name_b:
                out.append({"left": {"name": name_a, "source": source_a},
                            "right": {"name": name_b, "source": source_b},
                            "signal": "same_name", "confidence": 1.0})
                continue
            signal, score = _similarity(path_a, path_b)
            if signal:
                out.append({"left": {"name": name_a, "source": source_a},
                            "right": {"name": name_b, "source": source_b},
                            "signal": signal, "confidence": round(score, 4)})
    return out


def report(*, root: Path, state_dir: Path | None = None) -> dict:
    root = _root(root)
    _, data = _manifest(root)
    inventory = _local_inventory(root)
    authorized = _authorized_inventory(root, inventory)
    provenance = _candidate_provenance(root, state_dir)
    usage = _usage(root, state_dir, inventory)
    versions = {key: item["version"] for key, item in usage.items() if item.get("version")}
    revisions = _revision_evidence(state_dir, versions)
    archive_policy = _archive_protection_policy(root)
    provenance_by_source = {}
    for item in provenance:
        provenance_by_source.setdefault(item["source"], []).append(item)
    skills = []
    for name, sources in inventory.items():
        for source in sources:
            evidence = usage.get((name, source), {})
            candidates = provenance_by_source.get(source, [])
            pinned = data["pins"].get(name) == source
            selected = source in authorized.get(name, [])
            protected = _protected_from_archive(archive_policy, name)
            eligible = any(item.get("lineage_eligible")
                           for item in candidates)
            skills.append({"name": name, "source": source, "pinned": pinned,
                "selected_for_learning": selected,
                "version": evidence.get("version"), "usage": evidence,
                "revision_evidence": revisions.get((name, source), []),
                "provenance": candidates,
                "archive_eligible": bool(eligible and not pinned and not protected and selected),
                "archive_blockers": (["pinned"] if pinned else []) +
                    (["protected_from_archive"] if protected else []) +
                    ([] if selected else ["not_selected_for_learning"]) +
                    ([] if eligible else ["no_applied_skillcraft_created_package_evidence"])})
    return {"status": "ok", "inventory": skills, "duplicates": _duplicates(root, inventory),
            "archives": sorted(data["archives"].values(), key=lambda item: item["archive_id"]),
            "policy": {"automatic_archival": False,
                       "similarity_rule": "same exact name or SKILL.md token Jaccard >= 0.90 with >=20 unique tokens"}}


def pin(*, root: Path, skill: str, source: str, state_dir: Path | None = None) -> dict:
    root = _root(root)
    inventory = _authorized_inventory(root, _local_inventory(root))
    if source not in inventory.get(skill, []):
        raise ValueError("curator_skill_not_in_local_inventory")
    path, data = _manifest(root)
    data["pins"][skill] = source
    _atomic_json(path, data)
    return {"status": "pinned", "name": skill, "source": source}


def unpin(*, root: Path, skill: str, state_dir: Path | None = None) -> dict:
    root = _root(root)
    path, data = _manifest(root)
    source = data["pins"].pop(skill, None)
    _atomic_json(path, data)
    return {"status": "unpinned" if source else "not_pinned", "name": skill, "source": source}


def _package_hash(path: Path) -> str:
    from scripts.utils import tree_hash
    for item in path.rglob("*"):
        if item.is_symlink():
            raise ValueError("curator_package_symlink_denied")
        if not (item.is_dir() or item.is_file()):
            raise ValueError("curator_package_entry_unsupported")
    return tree_hash(path)


def archive(*, root: Path, skill: str, source: str, state_dir: Path | None = None,
            expected: tuple[str, str] | None = None, reason: str | None = None,
            replacement: tuple[str, str] | None = None, replacement_modes: str | None = None,
            verification: dict | None = None, guard=None, verify_replacement=None) -> dict:
    root = _root(root)
    inventory = _authorized_inventory(root, _local_inventory(root))
    if source not in inventory.get(skill, []):
        raise ValueError("curator_skill_not_in_local_inventory")
    package = _inside_no_links(root, Path(source))
    if package.name != skill or package.parent.relative_to(root).as_posix() not in SKILL_ROOTS:
        raise ValueError("curator_archive_scope_denied")
    data_path, data = _manifest(root)
    if data["pins"].get(skill) == source:
        raise ValueError("curator_pinned_skill")
    provenance = _candidate_provenance(root, state_dir)
    owned = [item for item in provenance if item["source"] == source and item.get("lineage_eligible")]
    if not owned:
        raise ValueError("curator_archive_requires_applied_created_candidate")
    package_hash = _package_hash(package)
    if expected is not None:
        from scripts.learning_promotion import tree_modes

        if (package_hash, tree_modes(package)) != expected:
            raise ValueError("curator_archive_version_changed")
    if replacement is not None:
        from scripts.learning_promotion import tree_modes

        def check_destination():
            destination = _inside_no_links(root, Path(replacement[0]))
            if (_package_hash(destination) != replacement[1] or tree_modes(destination) != replacement_modes):
                raise ValueError("curator_archive_replacement_changed")

        if expected is None or not replacement_modes or not verification:
            raise ValueError("curator_archive_replacement_requires_evaluation")
        check_destination()
    archive_id = uuid.uuid4().hex
    _state(root)
    archive_dir = _inside_no_links(root, Path(".skillcraft/curator/archives") / archive_id, exists=False)
    target = archive_dir / skill
    if target.exists() or target.is_symlink():
        raise ValueError("curator_archive_collision")
    archive_dir.mkdir(parents=True, mode=0o700)
    entry = {"archive_id": archive_id, "name": skill, "source": source,
             "archived_path": target.relative_to(root).as_posix(), "sha256": package_hash,
             "candidate_ids": sorted({candidate_id for item in owned
                                      for candidate_id in item["lineage_candidate_ids"]}),
             "status": "prepared"}
    if reason:
        entry["reason"] = reason
    if replacement:
        entry["destination"], entry["destination_hash"] = replacement
        entry["destination_modes"] = replacement_modes
        entry["verification"] = verification
    if expected is not None:
        entry["modes"] = expected[1]
    data["archives"][archive_id] = entry
    _atomic_json(data_path, data)
    try:
        if guard is not None:
            guard()
        if _protected_from_archive(_archive_protection_policy(root), skill):
            raise ValueError("curator_protected_from_archive")
        _rename_noreplace(package, target)
    except Exception:
        data["archives"].pop(archive_id, None)
        _atomic_json(data_path, data)
        shutil.rmtree(archive_dir, ignore_errors=True)
        raise
    if expected is not None:
        try:
            if replacement is not None:
                check_destination()
                if verify_replacement is not None:
                    entry["verification"]["catalog"] = verify_replacement()
                    if _candidate_provenance(root, state_dir, moved=(package, target)) != owned:
                        raise ValueError("curator_archive_publication_changed")
                    if _protected_from_archive(_archive_protection_policy(root), skill):
                        raise ValueError("curator_protected_from_archive")
                    check_destination()
            if (_package_hash(target), tree_modes(target)) != expected:
                raise ValueError("curator_archive_version_changed")
        except Exception:
            # Leave the prepared record if another writer has recreated the original path.
            _rename_noreplace(target, package)
            data["archives"].pop(archive_id, None)
            _atomic_json(data_path, data)
            archive_dir.rmdir()
            raise
    entry["status"] = "archived"
    _atomic_json(data_path, data)
    return {"status": "archived", **entry}


def restore(*, root: Path, archive_id: str, state_dir: Path | None = None) -> dict:
    root = _root(root)
    archive_id = _safe_id(archive_id)
    data_path, data = _manifest(root)
    entry = data["archives"].get(archive_id)
    if not isinstance(entry, dict) or entry.get("status") not in {"prepared", "archived"}:
        raise ValueError("curator_archive_not_found")
    source = _inside_no_links(root, Path(entry.get("source", "")), exists=False)
    archived = _inside_no_links(root, Path(entry.get("archived_path", "")))
    if (source.name != entry.get('name') or source.parent.relative_to(root).as_posix() not in SKILL_ROOTS
            or archived != _state(root) / 'archives' / archive_id / source.name):
        raise ValueError('curator_restore_scope_denied')
    if source.exists() or source.is_symlink():
        raise ValueError("curator_restore_conflict_destination_exists")
    if _package_hash(archived) != entry.get("sha256"):
        raise ValueError("curator_archive_hash_mismatch")
    if entry.get("modes"):
        from scripts.learning_promotion import tree_modes

        if tree_modes(archived) != entry["modes"]:
            raise ValueError("curator_archive_mode_mismatch")
    source.parent.mkdir(parents=True, exist_ok=True)
    _inside_no_links(root, source.parent)
    _rename_noreplace(archived, source)
    entry["status"] = "restored"
    _atomic_json(data_path, data)
    return {"status": "restored", "archive_id": archive_id,
            "name": entry["name"], "source": entry["source"]}


def dispatch(action: str, *, root: Path, skill: str | None = None,
             source: str | None = None, archive_id: str | None = None,
             state_dir: Path | None = None) -> dict:
    """Public action dispatcher: report, pin, unpin, archive, or restore."""
    if action == "report":
        return report(root=root, state_dir=state_dir)
    root = _root(root)
    if not ((action == "pin" and skill and source)
            or (action == "unpin" and skill)
            or (action == "archive" and skill and source)
            or (action == "restore" and archive_id)):
        raise ValueError("curator_action_arguments_invalid")
    with _mutation_lock(root):
        candidate_guard = nullcontext()
        if action in {"archive", "restore"}:
            from scripts.learning_candidates import _candidate_lock
            candidate_state = _candidate_state(root, state_dir)
            if candidate_state is not None:
                candidate_guard = _candidate_lock(candidate_state.absolute())
        with candidate_guard:
            if action == "pin" and skill and source:
                return pin(root=root, skill=skill, source=source, state_dir=state_dir)
            if action == "unpin" and skill:
                return unpin(root=root, skill=skill, state_dir=state_dir)
            if action == "archive" and skill and source:
                return archive(root=root, skill=skill, source=source, state_dir=state_dir)
            if action == "restore" and archive_id:
                return restore(root=root, archive_id=archive_id, state_dir=state_dir)
    raise ValueError("curator_action_arguments_invalid")
