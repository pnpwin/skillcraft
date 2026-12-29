"""Fail-closed verification and atomic promotion for learned skill snapshots."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import ctypes
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
from typing import Callable
import uuid

_rollback_check = ContextVar("scheduled_rollback_check", default=None)


@contextmanager
def checking_rollback(check):
    """Keep outer permission checks active during nested recovery."""
    previous = _rollback_check.get()

    def recheck():
        if previous is not None:
            previous()
        check()

    token = _rollback_check.set(recheck)
    try:
        yield
    finally:
        _rollback_check.reset(token)


def check_rollback():
    """A nested lock can outlive the last approval read by the scheduler."""
    check = _rollback_check.get()
    if check is not None:
        check()


SAFE_SUFFIXES = frozenset({
    ".md", ".txt", ".rst", ".json", ".jsonl", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".csv", ".tsv",
})
EXECUTABLE_MANIFESTS = frozenset({
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "pyproject.toml",
    "setup.py", "setup.cfg", "requirements.txt", "tox.ini", "pytest.ini",
    "Cargo.toml", "Cargo.lock", "go.mod", "go.sum", "Makefile", "Dockerfile", "plugin.json",
})


def _tree_hash(path: Path, *, recheck: Callable[[], None] | None = None) -> str:
    """Match scripts.utils.tree_hash without importing its optional YAML stack."""
    root = Path(path)
    digest = hashlib.sha256()
    if root.is_symlink():
        raise ValueError(f"Symlink in snapshot: {root}")
    if not root.is_dir():
        raise ValueError(f"Snapshot must be a directory: {root}")
    for item in sorted(root.rglob("*")):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Symlink in snapshot: {item}")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Unsupported filesystem entry: {item}")
        if recheck is not None:
            recheck()
        digest.update(item.relative_to(root).as_posix().encode() + b"\0" + item.read_bytes() + b"\0")
    return digest.hexdigest()


def tree_modes(root: Path) -> str:
    """Fingerprint paths and permissions separately from the package content hash."""
    digest = hashlib.sha256()
    for path in [root, *sorted(root.rglob("*"))]:
        mode = stat.S_IMODE(path.lstat().st_mode)
        digest.update(f"{path.relative_to(root).as_posix()}\0{mode:o}\0".encode())
    return digest.hexdigest()


def directory_identity(path: Path) -> dict | None:
    """Identify a directory across renames without following a symlink."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    identity = {"device": info.st_dev, "inode": info.st_ino}
    if hasattr(info, "st_birthtime"):
        identity["birthtime"] = info.st_birthtime
    return identity


def _matches_tree(path: Path, expected_hash: str, expected_modes: str | None = None, *,
                  recheck: Callable[[], None] | None = None) -> bool:
    return (_tree_hash(path, recheck=recheck) == expected_hash
            and (expected_modes is None or tree_modes(path) == expected_modes))


def _changed_files(original: Path | None, candidate: Path) -> list[str]:
    """Return changed relative paths, rejecting non-regular filesystem entries."""
    before, after = {}, {}
    for root, result in ((original, before), (candidate, after)):
        if root is None:
            continue
        if root.is_symlink() or not root.is_dir():
            raise ValueError(f"Snapshot must be a real directory: {root}")
        for path in root.rglob("*"):
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"Symlinks are not permitted in snapshots: {path}")
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Unsupported filesystem entry: {path}")
            relative = path.relative_to(root).as_posix()
            result[relative] = (hashlib.sha256(path.read_bytes()).hexdigest(), info.st_mode & 0o111)
    return sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))


def _container_runtime() -> str:
    for name in ("docker", "podman"):
        executable = shutil.which(name)
        if executable:
            return executable
    raise RuntimeError("verification_unavailable: no Docker or Podman runtime")


def _local_image_id(runtime: str) -> str:
    image = os.environ.get("SKILLCRAFT_TEST_IMAGE", "")
    if not image:
        raise RuntimeError("verification_unavailable: SKILLCRAFT_TEST_IMAGE is not configured")
    result = subprocess.run(
        [runtime, "image", "inspect", "--format", "{{.Id}}", image],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=30, check=False,
    )
    image_id = result.stdout.strip()
    if result.returncode or not image_id.startswith("sha256:"):
        raise RuntimeError("verification_unavailable: configured test image is not present locally")
    return image_id


def _validate_test_commands(commands: list[list[str]]) -> None:
    if not isinstance(commands, list) or not commands or any(
        not isinstance(command, list) or not command
        or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in command)
        for command in commands
    ):
        raise ValueError("verification_required: tests must be nonempty command vectors")


def macos_verification_fingerprint(allowed_tests: list[list[str]]) -> dict:
    if allowed_tests == []:
        return {}
    from scripts.learning_macos_verification import fingerprint

    _validate_test_commands(allowed_tests)
    return fingerprint(allowed_tests)


def _run_isolated_tests(candidate: Path, frozen_source: Path, allowed_tests: list[list[str]]) -> None:
    """Run configured vectors with no network and read-only input snapshots."""
    _validate_test_commands(allowed_tests)
    if sys_platform() == "darwin":
        from scripts.learning_macos_verification import run

        run(candidate, frozen_source, allowed_tests)
        return
    runtime = _container_runtime()
    image_id = _local_image_id(runtime)  # Pin the local immutable ID; never pull a tag.
    args = [runtime, "run", "--rm", "--pull=never", "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=128",
            "--memory=1g", "--cpus=1", "--user=65534:65534",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m",
            "--mount", f"type=bind,src={candidate},dst=/candidate,readonly",
            "--mount", f"type=bind,src={frozen_source},dst=/verification,readonly",
            "--workdir", "/candidate", image_id]
    for command in allowed_tests:
        vector = [arg.replace("{candidate}", "/candidate").replace("{verification}", "/verification")
                  for arg in command]
        result = subprocess.run(args + vector, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, timeout=600, check=False)
        if result.returncode:
            raise RuntimeError(f"verification_failed: isolated test exited {result.returncode}")


def requires_code_verification(original: Path | None, candidate: Path) -> bool:
    """Classify changed executable resources without running them."""
    return any(
        Path(name).suffix.lower() not in SAFE_SUFFIXES
        or "scripts" in Path(name).parts
        or Path(name).name in EXECUTABLE_MANIFESTS
        or ((candidate / name).is_file() and (candidate / name).stat().st_mode & 0o111)
        for name in _changed_files(original, candidate)
    )


def verify_code(original: Path | None, candidate: Path, allowed_tests: list[list[str]], out: Path,
                *, allow_executable: bool = True, original_hash: str | None = None,
                candidate_hash: str | None = None) -> bool:
    """Verify executable changes in isolation; preserve both input snapshots."""
    if not requires_code_verification(original, candidate):
        return False
    if not allow_executable:
        raise ValueError("manual_apply_required: executable changes require explicit apply")
    if not isinstance(allowed_tests, list) or not allowed_tests:
        raise ValueError("verification_required: executable changes need configured tests")
    output = Path(out)
    output.mkdir(parents=True, exist_ok=True)
    # Copy both snapshots before exposing them as read-only verification inputs.
    with tempfile.TemporaryDirectory(prefix="skillcraft-verify-") as temp:
        frozen = Path(temp) / "verification"
        if original is None:
            frozen.mkdir()
        elif _snapshot(original, frozen) != (original_hash or _tree_hash(original)):
            raise ValueError("candidate_source_hash_mismatch: test snapshot differs from the original")
        staged_candidate = Path(temp) / "candidate"
        if _snapshot(candidate, staged_candidate) != (candidate_hash or _tree_hash(candidate)):
            raise ValueError("candidate_hash_mismatch: test snapshot differs from the staged candidate")
        # A non-root container user needs to read these disposable copies even
        # when the owner's project and private candidate use mode 0700.
        for root in (frozen, staged_candidate):
            root.chmod(0o555)
            for entry in root.rglob("*"):
                executable = entry.is_dir() or entry.stat().st_mode & 0o111
                entry.chmod(0o555 if executable else 0o444)
        _run_isolated_tests(staged_candidate.resolve(), frozen.resolve(), allowed_tests)
    return True


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {path}")


def _atomic_exchange(first: Path, second: Path) -> bool:
    """Exchange directory names and report whether the rename was synced."""
    first, second = Path(first), Path(second)
    if os.stat(first).st_dev != os.stat(second).st_dev:
        raise RuntimeError("atomic_exchange_unavailable: paths are on different filesystems")
    first_parent, second_parent = os.open(first.parent, os.O_RDONLY), os.open(second.parent, os.O_RDONLY)
    try:
        for parent_fd, path in ((first_parent, first), (second_parent, second)):
            entry = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISDIR(entry.st_mode):
                raise ValueError(f"atomic_exchange_refused: path is not a real directory: {path}")
        if sys_platform() == "darwin":
            libc = ctypes.CDLL(None, use_errno=True)
            function = getattr(libc, "renameatx_np", None)
            if function is None:
                raise RuntimeError("atomic_exchange_unavailable: renameatx_np is unavailable")
            function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            function.restype = ctypes.c_int
            result = function(first_parent, os.fsencode(first.name), second_parent, os.fsencode(second.name), 0x00000002)
        elif sys_platform() == "linux":
            libc = ctypes.CDLL(None, use_errno=True)
            function = getattr(libc, "renameat2", None)
            if function is None:
                raise RuntimeError("atomic_exchange_unavailable: renameat2 is unavailable")
            function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            function.restype = ctypes.c_int
            result = function(first_parent, os.fsencode(first.name), second_parent, os.fsencode(second.name), 2)
        else:
            raise RuntimeError("atomic_exchange_unavailable: unsupported operating system")
        if result != 0:
            code = ctypes.get_errno()
            raise RuntimeError(f"atomic_exchange_failed: {os.strerror(code)}")
        durable = True
        for parent_fd in {first_parent, second_parent}:
            try:
                os.fsync(parent_fd)
            except OSError:
                # The exchange already succeeded. The caller must verify both
                # trees and retain a rollback route even if durability is unknown.
                durable = False
        return durable
    finally:
        os.close(first_parent)
        os.close(second_parent)


def sys_platform() -> str:
    # Kept tiny and injectable in tests without changing the public API.
    import sys
    return sys.platform


def _lock(state: Path):
    import fcntl
    _reject_symlink(state, "state")
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    state.chmod(0o700)
    lock_path = state / ".learning-promotion.lock"
    _reject_symlink(lock_path, "lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    return descriptor


class _RestoreCopies(ExitStack):
    """Keep handles for our pre-exchange copies until rollback commits."""

    keep = False

    def track(self, path: Path, copied: dict) -> int:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.callback(os.close, fd)
        self.callback(self._discard, path, fd, copied)
        return fd

    def _discard(self, path: Path, fd: int, copied: dict):
        if self.keep:
            return
        # copystat can change birth time on macOS and preserve read-only
        # directories. Only touch the copy we opened, even if its name moves.
        def still_here():
            try:
                return os.path.samestat(os.fstat(fd), path.lstat())
            except FileNotFoundError:
                return False

        if not still_here():
            return
        for root, dirs, files, parent in os.fwalk('.', topdown=False, follow_symlinks=False, dir_fd=fd):
            # A directory handle alone does not establish ownership of its contents.
            for name in files:
                before = copied.get(Path(root) / name)
                now = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if (before is None or not os.path.samestat(before, now)
                        or before.st_size != now.st_size or before.st_mtime_ns != now.st_mtime_ns):
                    return
            if not os.fstat(parent).st_mode & stat.S_IWUSR:
                os.fchmod(parent, 0o700)
            for name in files:
                os.unlink(name, dir_fd=parent)
            for name in dirs:
                os.rmdir(name, dir_fd=parent)
        if still_here():
            path.rmdir()


def _snapshot(source: Path, destination: Path, *, recheck=None, cleanup=None) -> str:
    source = Path(source)
    _tree_hash(source, recheck=recheck)  # Validate the complete tree before copying it.
    if recheck is None:
        shutil.copytree(source, destination, symlinks=False, copy_function=shutil.copy2)
    else:
        recheck()
        handle = None
        copied = {}

        def copy(src, dst):
            nonlocal handle
            # copytree creates the root exclusively before its first file.
            if handle is None:
                handle = cleanup.track(destination, copied)
            recheck()
            if not os.path.samestat(os.fstat(handle), destination.lstat()) or os.path.lexists(dst):
                raise ValueError("promotion_conflict: destination changed during restore")
            result = shutil.copy2(src, dst)
            copied[Path(dst).relative_to(destination)] = Path(dst).lstat()
            return result

        shutil.copytree(source, destination, symlinks=False, copy_function=copy)
        if handle is None:
            cleanup.track(destination, copied)
    for root, dirs, files in os.walk(destination, topdown=False):
        for name in files:
            if recheck is not None:
                recheck()
            path = Path(root) / name
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
        directory = Path(root)
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return _tree_hash(destination, recheck=recheck)


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _record_bytes(record: dict) -> bytes:
    return (json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def write_recovery_record(record_path: Path | None, record: dict) -> os.stat_result | None:
    """Atomically sync a recovery record. Remember its file during a scheduled rollback."""
    if record_path is None:
        return
    return _write_record_bytes(Path(record_path).absolute(), _record_bytes(record))


def _write_record_bytes(destination: Path, payload: bytes) -> os.stat_result | None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink(destination, "record")
    fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            installed = os.fstat(handle.fileno()) if _rollback_check.get() is not None else None
        os.replace(temporary, destination)
        _fsync_directory(destination.parent)
        return installed
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _cancel_rollback_intent(path, installed, record, previous):
    # A catalog retry interprets even an unexecuted rollback as a prior
    # rejection. Undo only this attempt's write under the promotion lock.
    if installed is None:
        return path is None
    path = Path(path).absolute()
    if not os.path.samestat(path.lstat(), installed) or path.read_bytes() != _record_bytes(record):
        return False
    if previous is None:
        path.unlink()
        _fsync_directory(path.parent)
    else:
        _write_record_bytes(path, previous)
    return True


def _verify_exchange(source: Path, stage: Path, record: dict, *, expected_displaced_identity=None,
                     expected_active_identity=None, restore_displaced=True, recheck=None) -> None:
    try:
        displaced_matches = ((expected_displaced_identity is None or
                              directory_identity(stage) == expected_displaced_identity)
                             and _matches_tree(stage, record["before_hash"], record.get("before_modes"), recheck=recheck))
    except (OSError, ValueError):
        displaced_matches = False
    active_matches = ((expected_active_identity is None or directory_identity(source) == expected_active_identity)
                      and _matches_tree(source, record["after_hash"], record.get("after_modes"), recheck=recheck))
    if not displaced_matches:
        if not restore_displaced:
            raise ValueError("promotion_conflict: displaced tree changed before recovery")
        # Preserve either tree if an editor also touched the newly active copy.
        if not active_matches:
            raise RuntimeError(f"promotion_conflict: both trees changed; displaced tree is at {stage}")
        durable = _atomic_exchange(source, stage)
        detail = " (directory sync failed)" if durable is False else ""
        raise ValueError("source_hash_mismatch: a concurrent edit was restored after exchange" + detail)
    if not active_matches:
        raise RuntimeError("promotion_integrity_error: promoted content hash differs")


def _exchange_parent(source: Path, state: Path) -> Path:
    """Keep exchange snapshots off the skill catalog while staying on its volume."""
    if source.parent.stat().st_dev == state.stat().st_dev:
        directory = state.resolve() / "exchanges"
    else:
        archive = source.parent / ".archive"
        _reject_symlink(archive, "exchange archive")
        directory = archive / "skillcraft-exchanges"
    _reject_symlink(directory, "exchange directory")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


def _valid_exchange_path(source: Path, stage: Path, state: Path, operation: str) -> bool:
    parent = source.parent.resolve()
    allowed = {parent, state.resolve() / "exchanges", parent / ".archive" / "skillcraft-exchanges"}
    return (stage.parent in allowed and stage.parent.resolve() == stage.parent
            and stage.name.startswith(f".{source.name}.{operation}-"))


def recover_exchange(source: Path, record: dict, state: Path, *, require_directory_identity=False, recheck=None) -> bool:
    """Reconcile a recorded operation if its candidate is currently active."""
    source = Path(source).resolve(strict=True)
    stage = Path(record["exchange_stage"])
    if record["source"] != str(source) or not _valid_exchange_path(source, stage, state, "promotion"):
        raise ValueError("promotion_record_mismatch: record does not belong to this source")
    descriptor = _lock(state)
    try:
        check_rollback()
        identity = record.get("directory_identity") if require_directory_identity else None
        if require_directory_identity and (not identity or directory_identity(source) != identity):
            return False
        if not _matches_tree(source, record["after_hash"], record.get("after_modes"), recheck=recheck):
            return False
        if stage.parent == source.parent and not stage.exists() and not stage.is_symlink():
            stage = _exchange_parent(source, state) / stage.name
            if not _matches_tree(stage, record["before_hash"], record.get("before_modes"), recheck=recheck):
                raise ValueError("promotion_archive_mismatch: archived exchange copy changed")
        _verify_exchange(source, stage, record, expected_active_identity=identity,
                         restore_displaced=not require_directory_identity, recheck=recheck)
        try:
            _fsync_directory(source.parent)
            if stage.parent != source.parent:
                _fsync_directory(stage.parent)
        except OSError:
            record["durability"] = "unknown"
        return True
    finally:
        os.close(descriptor)


def _promote_locked(source: Path, candidate: Path, expected_hash: str, state: Path,
                    expected_candidate_hash: str | None = None,
                    record_path: Path | None = None, *,
                    expected_source_modes: str | None = None,
                    expected_candidate_modes: str | None = None,
                    track_directory_identity: bool = False,
                    expected_source_identity: dict | None = None,
                    before_write=None, recheck=None, cleanup=None) -> dict:
    source, candidate, state = Path(source), Path(candidate), Path(state)
    for path, name in ((source, "source"), (candidate, "candidate")):
        _reject_symlink(path, name)
        if not path.is_dir():
            raise ValueError(f"{name} must be a directory: {path}")
    source, candidate = source.resolve(strict=True), candidate.resolve(strict=True)
    if source.resolve() == candidate.resolve():
        raise ValueError("source and candidate must be distinct directories")
    candidate_hash = _tree_hash(candidate, recheck=recheck)
    if expected_candidate_hash is not None and candidate_hash != expected_candidate_hash:
        raise ValueError("candidate_hash_mismatch: candidate differs from its verified fingerprint")
    before_hash = _tree_hash(source, recheck=recheck)
    if before_hash != expected_hash:
        raise ValueError("source_hash_mismatch: source changed since it was inspected")
    before_modes = tree_modes(source)
    candidate_modes = tree_modes(candidate)
    if expected_source_modes is not None and before_modes != expected_source_modes:
        raise ValueError("source_mode_mismatch: permissions changed since verification")
    if expected_candidate_modes is not None and candidate_modes != expected_candidate_modes:
        raise ValueError("candidate_mode_mismatch: permissions changed since verification")
    snapshots = state / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    suffix = f"{int(time.time())}-{uuid.uuid4().hex}"
    backup = snapshots / f"before-{before_hash}-{suffix}"
    candidate_snapshot = snapshots / f"candidate-{candidate_hash}-{suffix}"
    snapshot = partial(_snapshot, recheck=recheck, cleanup=cleanup) if recheck is not None else _snapshot
    backup_hash = snapshot(source, backup)
    if backup_hash != before_hash or tree_modes(backup) != before_modes:
        raise ValueError("source_hash_mismatch: backup differs from the verified source")
    if snapshot(candidate, candidate_snapshot) != candidate_hash or tree_modes(candidate_snapshot) != candidate_modes:
        raise ValueError("candidate_hash_mismatch: candidate changed while snapshotting")
    _fsync_directory(snapshots)
    stage = _exchange_parent(source, state) / f".{source.name}.promotion-{uuid.uuid4().hex}"
    if (snapshot(candidate, stage) != candidate_hash
            or not _matches_tree(candidate, candidate_hash, candidate_modes, recheck=recheck)):
        raise ValueError("candidate_hash_mismatch: candidate changed while staging")
    preserve_identity = track_directory_identity or expected_source_identity is not None
    staged_identity = directory_identity(stage) if preserve_identity else None
    if preserve_identity and staged_identity is None:
        raise ValueError("candidate_identity_missing: staged directory changed")
    if before_write is not None:
        try:
            before_write(source, stage)
        except Exception:
            if cleanup is None:
                shutil.rmtree(stage, ignore_errors=True)
            raise
    record = {"source": str(source), "before_hash": before_hash,
              "after_hash": candidate_hash, "before_modes": before_modes, "after_modes": candidate_modes,
              "backup": str(backup.resolve()),
              "backup_hash": backup_hash, "candidate_snapshot": str(candidate_snapshot.resolve()),
              "candidate_hash": candidate_hash, "exchange_stage": str(stage),
              "timestamp": time.time()}
    if track_directory_identity:
        record["directory_identity"] = staged_identity
    previous = None
    if record_path is not None and _rollback_check.get() is not None:
        _reject_symlink(Path(record_path), "record")
        try:
            previous = Path(record_path).read_bytes()
        except FileNotFoundError:
            pass
    installed = write_recovery_record(record_path, record)
    if not _matches_tree(stage, candidate_hash, candidate_modes, recheck=recheck):
        raise ValueError("candidate_hash_mismatch: staged copy changed before exchange")
    if not _matches_tree(source, before_hash, before_modes, recheck=recheck):
        raise ValueError("source_hash_mismatch: source changed before exchange")
    if preserve_identity and directory_identity(stage) != staged_identity:
        raise ValueError("candidate_identity_mismatch: staged directory changed before exchange")
    if expected_source_identity is not None and directory_identity(source) != expected_source_identity:
        raise ValueError("rollback_identity_mismatch: source directory was replaced before exchange")
    # The durable intent and the final tree checks can also block.
    try:
        check_rollback()
    except Exception:
        if (_cancel_rollback_intent(record_path, installed, record, previous)
                and cleanup is None
                and staged_identity and directory_identity(stage) == staged_identity
                and _matches_tree(stage, candidate_hash, candidate_modes)):
            shutil.rmtree(stage, ignore_errors=True)
        raise
    try:
        durable = _atomic_exchange(source, stage)
    except BaseException:
        # A failed system call leaves both directories in place. If either
        # moved, preserve the rollback route even on an interrupted return.
        if cleanup is not None and (not expected_source_identity or not staged_identity
                                    or directory_identity(source) != expected_source_identity
                                    or directory_identity(stage) != staged_identity):
            cleanup.keep = True
        raise
    if cleanup is not None:
        cleanup.keep = True
    _verify_exchange(source, stage, record, expected_displaced_identity=expected_source_identity,
                     expected_active_identity=staged_identity)
    if durable is False:
        record["durability"] = "unknown"
    return record


def promote(source: Path, candidate: Path, expected_hash: str, state: Path, *,
            expected_candidate_hash: str | None = None,
            record_path: Path | None = None,
            expected_source_modes: str | None = None,
            expected_candidate_modes: str | None = None,
            track_directory_identity: bool = False,
            curator_root: Path | None = None,
            before_write=None) -> dict:
    """Atomically exchange snapshots if source still matches its expected hash."""
    source, candidate, state = Path(source).absolute(), Path(candidate).absolute(), Path(state).absolute()
    descriptor = _lock(state)
    try:
        with ExitStack() as locks:
            def authorize(live, staged):
                if before_write is not None:
                    before_write(live, staged)
                if curator_root is not None:
                    from scripts.learning_curator import automatic_revision

                    locks.enter_context(automatic_revision(curator_root, live))

            return _promote_locked(source, candidate, expected_hash, state, expected_candidate_hash, record_path,
                                   expected_source_modes=expected_source_modes,
                                   expected_candidate_modes=expected_candidate_modes,
                                   track_directory_identity=track_directory_identity, before_write=authorize)
    finally:
        os.close(descriptor)


def rollback(source: Path, record: dict, state: Path, *, record_path: Path | None = None,
             require_directory_identity: bool = False, recheck: Callable[[], None] | None = None) -> dict:
    """Restore a promoted snapshot only if the live source still matches the record."""
    source, state = Path(source).absolute(), Path(state).absolute()
    descriptor = _lock(state)
    try:
        check_rollback()
        if str(source.resolve()) != record.get("source"):
            raise ValueError("rollback_source_mismatch: record belongs to another source")
        _reject_symlink(source, "source")
        identity = record.get("directory_identity") if require_directory_identity else None
        if require_directory_identity and not identity:
            raise ValueError("rollback_identity_missing: no recorded revision directory")
        if identity and directory_identity(source) != identity:
            raise ValueError("rollback_identity_mismatch: source directory was replaced")
        if not _matches_tree(source, record.get("after_hash"), record.get("after_modes"), recheck=recheck):
            raise ValueError("rollback_hash_mismatch: source changed after promotion")
        backup = Path(record.get("backup", ""))
        _reject_symlink(backup, "backup")
        backup_hash = _tree_hash(backup, recheck=recheck)
        if backup_hash != record.get("backup_hash") or (
                record.get("before_modes") is not None and tree_modes(backup) != record["before_modes"]):
            raise ValueError("rollback_backup_mismatch: backup snapshot changed")
        with _RestoreCopies() as cleanup:
            return _promote_locked(source, backup, record.get("after_hash", ""), state,
                                   backup_hash, record_path,
                                   expected_source_modes=record.get("after_modes"),
                                   expected_candidate_modes=record.get("before_modes"),
                                   track_directory_identity=require_directory_identity,
                                   expected_source_identity=identity,
                                   before_write=lambda *_: check_rollback(), recheck=recheck,
                                   cleanup=cleanup if recheck is not None else None)
    finally:
        os.close(descriptor)
