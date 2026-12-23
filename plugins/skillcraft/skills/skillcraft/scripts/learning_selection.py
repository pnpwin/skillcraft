"""Discover user-authored local skills without traversing managed installs."""

from __future__ import annotations

import errno
import json
from pathlib import Path
import stat
from typing import NamedTuple

from scripts.utils import parse_frontmatter, safe_id


_PROJECT_ROOTS = (
    ".agents/skills",
    ".codex/skills",
    ".hermes/skills",
    ".opencode/skills",
    "opencode/skills",
)
_HOME_ROOTS = (
    ".agents/skills",
    ".codex/skills",
    ".hermes/skills",
    ".opencode/skills",
    ".config/opencode/skills",
    "opencode/skills",
)
_EXCLUDED_PARTS = {
    ".git", ".system", "cache", "caches", "marketplace", "marketplaces",
    "node_modules", "plugins", "plugin", "bundled", "vendor",
}
_PACKAGE_MARKERS = (
    "plugin.json",
    ".codex-plugin/plugin.json",
    ".claude-plugin/plugin.json",
    "marketplace.json",
    "openclaw.plugin.json",
    ".codex-marketplace-install.json",
)


class DiscoveryGap(NamedTuple):
    """Unverified source, or directory with unknown children when name is None."""
    path: Path
    name: str | None
    may_link: bool


def _mode(path: Path, *, follow_symlinks=False) -> int:
    """Distinguish an absent optional path from an incomplete search.

    Path.is_file(), is_dir() and is_symlink() suppress all OSErrors on
    supported Python versions. Use strict lookups for entries already seen.
    """
    try:
        return path.stat(follow_symlinks=follow_symlinks).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return 0
    except OSError as exc:
        if follow_symlinks and exc.errno == errno.ELOOP:
            return 0
        raise


def _any_confirmed(items, check):
    """An independent positive result is conclusive even if another lookup failed."""
    failure = None
    for item in items:
        try:
            if check(item):
                return True
        except OSError as exc:
            failure = exc
    if failure is not None:
        raise failure
    return False


def _package_marker(directory: Path, *, git=False) -> bool:
    def present(marker):
        if marker == ".git":
            return _mode(directory / marker) != 0
        return stat.S_ISREG(_mode(directory / marker, follow_symlinks=True))

    return _any_confirmed((".git", *_PACKAGE_MARKERS) if git else _PACKAGE_MARKERS, present)


def _skill_id(skill_file: Path) -> str | None:
    try:
        name = safe_id(skill_file.parent.name)
        metadata, _ = parse_frontmatter(skill_file.read_text(encoding="utf-8-sig"))
        return name if metadata.get("name", name) == name else None
    except UnicodeError:
        raise
    except ValueError:
        return None


def _bundled_names(manifest: Path) -> set[str]:
    mode = _mode(manifest)
    if not mode:
        return set()
    if not stat.S_ISREG(mode):
        raise ValueError("Invalid Hermes bundle manifest")
    names = set()
    with manifest.open("r", encoding="utf-8") as stream:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            name, separator, digest = line.partition(":")
            if not separator or not name or not digest:
                raise ValueError("Invalid Hermes bundle entry")
            names.add(name.casefold())
    return names


def _hub_paths(hub: Path) -> set[Path]:
    if stat.S_ISLNK(_mode(hub)):
        raise ValueError("Invalid Hermes Hub directory")
    lock_path = hub / "lock.json"
    mode = _mode(lock_path)
    if not mode:
        return set()
    if not stat.S_ISREG(mode):
        raise ValueError("Invalid Hermes Hub lock")
    installed = json.loads(lock_path.read_text(encoding="utf-8"))["installed"]
    if not isinstance(installed, dict):
        raise ValueError("Invalid Hermes Hub installed map")
    paths = set()
    for entry in installed.values():
        install_path = entry.get("install_path") if isinstance(entry, dict) else None
        if isinstance(install_path, str) and install_path:
            path = Path(install_path)
            if not path.is_absolute() and ".." not in path.parts:
                paths.add(path)
    return paths


def _managed_hermes(skills_root: Path, *, recheck=None) -> tuple[set[str], set[Path], bool]:
    """A complete file can still identify managed skills if the other fails."""
    valid = True
    if recheck is not None:
        recheck()
    try:
        names = _bundled_names(skills_root / ".bundled_manifest")
    except (OSError, ValueError):
        names, valid = set(), False
    if recheck is not None:
        recheck()
    try:
        paths = _hub_paths(skills_root / ".hub")
    except (OSError, ValueError, TypeError, KeyError):
        paths, valid = set(), False
    return names, paths, valid


def _excluded_directory(root: Path, relative: Path, *, optional=False) -> bool:
    """Exclude absent optional roots, links and managed descendants."""
    current = root
    failure = None
    for part in relative.parts:
        current = current / part
        kind = _mode(current)
        if not kind:
            if optional and not _mode(root / relative):
                return True
            # A visible descendant contradicts the missing ancestor. Verify
            # the ancestor itself before trusting any of its descendants.
            kind = current.lstat().st_mode
        if not stat.S_ISDIR(kind):
            return True
        try:
            if _package_marker(current, git=True):
                return True
        except OSError as exc:
            # Another component can still prove a managed installation.
            failure = exc
    if failure is not None:
        raise failure
    return False


def _skill_directories(directory: Path, *, hermes: bool, include_links: bool, managed, bundled, unresolved):
    """Only a Hermes top-level directory can hide a whole category."""
    for entry in sorted(directory.iterdir(), key=lambda p: p.name.casefold()):
        if entry.name.startswith(".") or entry.name.casefold() in _EXCLUDED_PARTS or entry in managed:
            continue
        bundle_name = entry.name.casefold() in bundled
        if bundle_name and not hermes:
            continue
        try:
            mode = entry.lstat().st_mode
            if stat.S_ISLNK(mode):
                if include_links and not bundle_name:
                    yield entry, True
                continue
            if not stat.S_ISDIR(mode):
                continue
            try:
                if _package_marker(entry, git=True):
                    continue
                known_origin = True
            except OSError:
                known_origin = False
            manifest = entry / "SKILL.md"
            possible_leaf = not bundle_name
            try:
                kind = _mode(manifest)
                if stat.S_ISLNK(kind):
                    # A linked manifest is never eligible. Dangling and
                    # cyclic links still allow a category's real children.
                    possible_leaf = False
                    if not hermes or stat.S_ISREG(_mode(manifest, follow_symlinks=True)):
                        continue
                leaf = stat.S_ISREG(kind)
            except OSError:
                leaf = None
            if possible_leaf and leaf is not False:
                if known_origin and leaf:
                    yield entry, False
                else:
                    unresolved.append(DiscoveryGap(entry, entry.name, False))
            if hermes and not leaf:
                # A bundle name alone does not identify a category. If its
                # marker is uncertain, check child metadata only. Never read
                # their contents or assume no other ID could be present.
                for child, linked in _skill_directories(
                        entry, hermes=False, include_links=include_links, managed=managed,
                        bundled=bundled, unresolved=unresolved):
                    if known_origin and leaf is False:
                        yield child, linked
                    else:
                        unresolved.append(DiscoveryGap(child, child.name, linked))
        except OSError:
            unresolved.append(DiscoveryGap(entry, None if hermes else entry.name, include_links))


def _has_managed_ancestry(path: Path) -> bool:
    """Reject known managed locations and package markers on their ancestors."""
    if any(part.casefold() in _EXCLUDED_PARTS for part in path.parts):
        return True
    return _any_confirmed((path, *path.parents), _package_marker)


def _canonical_hermes_excluded(target: Path, *, recheck=None) -> bool:
    """Positive evidence of a managed install wins over missing metadata elsewhere."""
    incomplete = False
    for ancestor in target.parents:
        manifest = ancestor / ".bundled_manifest"
        hub = ancestor / ".hub"
        try:
            if not (_mode(manifest) or stat.S_ISLNK(_mode(hub)) or _mode(hub / "lock.json")):
                continue
        except OSError:
            incomplete = True
            # The other metadata file may still identify a managed install.
        names, paths, valid = _managed_hermes(ancestor, recheck=recheck)
        relative = target.relative_to(ancestor)
        if target.name.casefold() in names or relative in paths or any(p in paths for p in relative.parents):
            return True
        try:
            if _excluded_directory(ancestor, relative):
                return True
        except OSError:
            incomplete = True
        if not valid:
            incomplete = True
    if incomplete:
        raise _UnknownProvenance
    return False


def _has_repo_below(root: Path, target: Path) -> bool:
    """Reject nested repositories from the approved root through the target."""
    relative = target.relative_to(root)
    markers = (root.joinpath(*relative.parts[:depth], ".git") for depth in range(1, len(relative.parts) + 1))
    return _any_confirmed(markers, _mode)


def _canonical_link_target(link: Path, *, approved_roots=None, recheck=None) -> Path | None:
    """Resolve a leaf link without reading skill contents."""
    try:
        if not stat.S_ISLNK(link.lstat().st_mode) or safe_id(link.name) != link.name:
            return None
        parent = link.parent.absolute()
        if stat.S_ISLNK(parent.lstat().st_mode):
            return None
        try:
            target = link.resolve(strict=True)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None
            raise
        if target.name != link.name:
            return None
        eligible = True if approved_roots is None else _link_eligibility(target, approved_roots)
        if eligible is False:
            return None
        if not stat.S_ISDIR(target.lstat().st_mode):
            return None
        managed = (_has_managed_ancestry, lambda path: _canonical_hermes_excluded(path, recheck=recheck))
        if _any_confirmed(managed, lambda check: check(target)):
            return None
        if eligible is None:
            raise _UnknownProvenance
        if not stat.S_ISREG(_mode(target / "SKILL.md")):
            return None
        return target
    except (FileNotFoundError, NotADirectoryError, RuntimeError, ValueError):
        return None


def _link_eligibility(target: Path, linked_skill_roots: tuple[Path, ...]) -> bool | None:
    """None allows checking for managed installs within a verified root only."""
    incomplete = False
    covered = False
    for approved in linked_skill_roots:
        approved = Path(approved)
        if not approved.is_absolute() or not target.is_relative_to(approved):
            continue
        try:
            canonical_root = approved.resolve(strict=True)
            if canonical_root != approved or not stat.S_ISDIR(canonical_root.lstat().st_mode):
                continue
            relative = target.relative_to(canonical_root)
            if not relative.parts:
                continue
            covered = True
            if not _has_repo_below(canonical_root, target):
                return True
        except (FileNotFoundError, NotADirectoryError, RuntimeError, ValueError):
            continue
        except OSError:
            incomplete = True
    if incomplete:
        if covered:
            return None
        raise _UnknownProvenance
    return False


def _under_linked_roots(target: Path, linked_skill_roots: tuple[Path, ...]) -> bool:
    """Whether a target is strictly below any canonical approved root."""
    for approved in linked_skill_roots:
        approved = Path(approved)
        if not approved.is_absolute():
            continue
        try:
            canonical_root = approved.resolve(strict=True)
            if canonical_root != approved or not canonical_root.is_dir():
                continue
            if target.relative_to(canonical_root).parts:
                return True
        except (OSError, RuntimeError, ValueError):
            continue
    return False


def _preview_crosses_checkout(root: Path, target: Path) -> bool:
    if target.is_relative_to(root) and _has_repo_below(root, target):
        return True
    checkouts = [directory for directory in (target, *target.parents)
                 if (directory / ".git").exists() or (directory / ".git").is_symlink()]
    return target in checkouts or len(checkouts) > 1


def _scope_roots(root: Path, scope: str, hermes_home: Path | None) -> dict[Path, bool]:
    paths = _PROJECT_ROOTS if scope == "project" else _HOME_ROOTS if scope == "home" else ()
    default_hermes = Path(".hermes/skills")
    roots = {Path(path): Path(path) == default_hermes for path in paths}
    if scope == "home" and hermes_home is not None:
        roots.pop(default_hermes)
        skills = hermes_home / "skills"
        if skills.is_relative_to(root):
            relative = skills.relative_to(root)
            if not any(part.casefold() in _EXCLUDED_PARTS for part in relative.parts):
                roots[relative] = True
    return roots


class _UnknownProvenance(Exception):
    """A linked skill's canonical owner could not be established."""


def _scope_candidates(root: Path, scope: str, *, include_links: bool, hermes_home: Path | None,
                      recheck=None, unresolved=None):
    if unresolved is None:
        unresolved = []
    for relative, hermes in _scope_roots(root, scope, hermes_home).items():
        skills_root = root / relative
        try:
            if _excluded_directory(root, relative, optional=True):
                continue
            names, paths, valid = _managed_hermes(skills_root, recheck=recheck) if hermes else (set(), set(), True)
            managed = {skills_root / path for path in paths}
            if skills_root in managed:
                continue
            for candidate, linked in _skill_directories(
                    skills_root, hermes=hermes, include_links=include_links, managed=managed,
                    bundled=names, unresolved=unresolved):
                if candidate.name.casefold() in names:
                    continue
                if valid:
                    yield candidate, linked
                else:
                    unresolved.append(DiscoveryGap(candidate, candidate.name, linked))
        except OSError:
            unresolved.append(DiscoveryGap(skills_root, None, include_links))


def linked_skill_target(link: Path, linked_skill_roots: tuple[Path, ...], *, recheck=None) -> Path | None:
    """Return an approved canonical skill directory for a safe leaf symlink.

    Approved roots are checked again at use time. The target must be strictly
    below one of them, and all canonical path and metadata exclusions apply.
    """
    try:
        return _linked_target(Path(link), linked_skill_roots, recheck=recheck)
    except (OSError, UnicodeError, _UnknownProvenance):
        return None


def _linked_target(link, linked_skill_roots, *, recheck):
    if not linked_skill_roots:
        return None
    target = _canonical_link_target(link, approved_roots=linked_skill_roots, recheck=recheck)
    if target is None:
        return None
    skill_file = target / "SKILL.md"
    if recheck is not None:
        recheck()
    if _skill_id(skill_file) != link.name:
        return None
    return target


def linked_root_candidates(
    root: Path,
    *,
    scope: str,
    linked_skill_roots: tuple[Path, ...] = (),
    hermes_home: Path | None = None,
    exclude=(),
    pins=None,
) -> dict[Path, tuple[tuple[str, Path], ...]]:
    """Propose canonical source roots for eligible linked local skill aliases.

    This preview checks paths and managed-install metadata only. It deliberately
    does not read ``SKILL.md`` contents; final discovery checks frontmatter after
    the user approves a root.
    """
    root = Path(root)
    if root.is_symlink():
        return {}
    root = root.resolve()
    excluded = set(exclude)
    pins = pins or {}
    grouped: dict[Path, set[tuple[str, Path]]] = {}
    for link, linked in _scope_candidates(root, scope, include_links=True, hermes_home=hermes_home):
        if not linked or link.name in excluded:
            continue
        alias = link.relative_to(root).as_posix()
        if link.name in pins and pins[link.name] != alias:
            continue
        try:
            target = _canonical_link_target(link)
            if target is None or _under_linked_roots(target, linked_skill_roots):
                continue
            candidate_root = target.parent
            if candidate_root == Path(candidate_root.anchor) or _preview_crosses_checkout(root, target):
                continue
        except (OSError, _UnknownProvenance):
            continue
        grouped.setdefault(candidate_root, set()).add((alias, target))
    return {
        candidate_root: tuple(sorted(aliases, key=lambda item: (item[0], item[1].as_posix())))
        for candidate_root, aliases in sorted(grouped.items(), key=lambda item: item[0].as_posix())
    }


def discover_local_skills(
    root: Path,
    *,
    scope: str,
    linked_skill_roots: tuple[Path, ...] = (),
    hermes_home: Path | None = None,
    recheck=None,
) -> dict[str, list[str]]:
    """Return exact skill IDs mapped to scope-relative source paths.

    ``root`` is the project root for ``scope="project"`` and the home root for
    ``scope="home"``. A selected Hermes profile replaces the default Hermes
    directory in home scope. Discovery is read-only and performed on every call.
    """
    # Curator reports all visible paths, including duplicates. Eligibility for
    # mutation is checked separately against the current Learning selection.
    sources, _ = discover_skill_sources(root, scope=scope, linked_skill_roots=linked_skill_roots,
                                        hermes_home=hermes_home, recheck=recheck)
    return {name: list(paths) for name, paths in sources.items()}


def discover_skill_sources(root: Path, *, scope: str, linked_skill_roots=(), hermes_home=None, recheck=None):
    """Return observed aliases and IDs whose uniqueness is unknown.

    A failed leaf read reserves its exact ID. None marks a root or category
    whose contents could include any ID. Neither result is cached.
    """
    root = Path(root)
    try:
        if not stat.S_ISDIR(_mode(root)):
            return {}, []
    except OSError:
        return {}, [DiscoveryGap(root, None, bool(linked_skill_roots))]
    unresolved: list[DiscoveryGap] = []
    found: dict[str, dict[str, Path]] = {}
    for skill_dir, linked in _scope_candidates(
        root, scope, include_links=bool(linked_skill_roots), hermes_home=hermes_home,
        recheck=recheck, unresolved=unresolved,
    ):
        name = skill_dir.name
        try:
            if linked:
                target = _linked_target(skill_dir, linked_skill_roots, recheck=recheck)
                if target is None:
                    continue
            else:
                target = skill_dir
                skill_file = skill_dir / "SKILL.md"
                if not stat.S_ISREG(skill_file.lstat().st_mode):
                    continue
                if recheck is not None:
                    recheck()
                if not _skill_id(skill_file):
                    continue
        except (OSError, UnicodeError, _UnknownProvenance):
            unresolved.append(DiscoveryGap(skill_dir, name, linked))
            continue
        found.setdefault(name, {})[skill_dir.relative_to(root).as_posix()] = target
    return {name: dict(sorted(paths.items())) for name, paths in sorted(found.items())}, unresolved
