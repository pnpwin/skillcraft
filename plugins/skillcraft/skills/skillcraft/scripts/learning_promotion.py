"""Fail-closed verification and atomic promotion for learned skill snapshots."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid

SAFE_SUFFIXES = frozenset({
    ".md", ".txt", ".rst", ".json", ".jsonl", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".csv", ".tsv",
})
EXECUTABLE_MANIFESTS = frozenset({
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "pyproject.toml",
    "setup.py", "setup.cfg", "requirements.txt", "tox.ini", "pytest.ini",
    "Cargo.toml", "Cargo.lock", "go.mod", "go.sum", "Makefile", "Dockerfile", "plugin.json",
})


def _tree_hash(path: Path) -> str:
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
        if stat.S_ISREG(info.st_mode):
            digest.update(item.relative_to(root).as_posix().encode() + b"\0" + item.read_bytes() + b"\0")
    return digest.hexdigest()


def tree_modes(root: Path) -> str:
    """Fingerprint paths and permissions separately from the package content hash."""
    digest = hashlib.sha256()
    for path in [root, *sorted(root.rglob("*"))]:
        mode = stat.S_IMODE(path.lstat().st_mode)
        digest.update(f"{path.relative_to(root).as_posix()}\0{mode:o}\0".encode())
    return digest.hexdigest()


def _matches_tree(path: Path, expected_hash: str, expected_modes: str | None = None) -> bool:
    return _tree_hash(path) == expected_hash and (expected_modes is None or tree_modes(path) == expected_modes)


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


def changed_code_paths(original: Path | None, candidate: Path) -> list[str]:
    """List changed executable script paths for caller-side behavioral coverage checks."""
    return [name for name in _changed_files(original, candidate)
            if Path(name).suffix.lower() in {".py", ".js", ".mjs", ".cjs", ".sh"}
            or ((candidate / name).is_file() and (candidate / name).stat().st_mode & 0o111)]


def builtin_syntax_tests(original: Path | None, candidate: Path) -> list[list[str]]:
    """Return side-effect-free syntax-only argv checks for changed Python, JavaScript, and shell files."""
    commands: list[list[str]] = []
    for name in _changed_files(original, candidate):
        path = Path(candidate) / name
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        candidate_arg = "{candidate}/" + name
        if suffix == ".py":
            commands.append([sys.executable, "-S", "-c",
                             "import sys; p=sys.argv[1]; compile(open(p,'rb').read(),p,'exec')", candidate_arg])
        elif suffix in {".js", ".mjs", ".cjs"}:
            node = shutil.which("node", path="/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin")
            if not node:
                raise RuntimeError("verification_unavailable: Node.js is required for JavaScript syntax checks")
            commands.append([node, "--check", candidate_arg])
        elif suffix == ".sh":
            commands.append(["/bin/bash", "-n", candidate_arg])
    return commands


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


def _run_isolated_tests(candidate: Path, frozen_source: Path, allowed_tests: list[list[str]]) -> None:
    """Run configured command vectors in a no-network, read-only local sandbox."""
    for command in allowed_tests:
        if not isinstance(command, list) or not command or any(not isinstance(arg, str) or not arg for arg in command):
            raise ValueError("verification_required: tests must be nonempty command vectors")
    if sys_platform() == "darwin":
        _run_seatbelt_tests(candidate, frozen_source, allowed_tests)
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


_SEATBELT = "/usr/bin/sandbox-exec"
_SEATBELT_TIMEOUT = 600
_SEATBELT_OUTPUT_LIMIT = 16 * 1024 * 1024
_SEATBELT_SCRATCH_MIB = 64


def _seatbelt_policy(candidate: Path, frozen_source: Path, writable: Path,
                     executable_paths: list[Path] | None = None) -> str:
    """Build a default-deny profile scoped to snapshots, system tools, and one temp dir."""
    candidate, frozen_source, writable = (p.resolve() for p in (candidate, frozen_source, writable))
    system = ("/System/Library", "/System/Cryptexes/OS", "/usr/lib", "/usr/share", "/usr/bin", "/bin",
              "/usr/sbin", "/sbin", "/private/var/db/dyld", "/Library/Apple/usr/lib")
    runtime_roots, runtime_dirs, runtime_files = _seatbelt_runtime_paths(executable_paths or ())
    readable = [candidate, frozen_source, writable]
    readable.extend(runtime_roots)
    readable.extend(runtime_dirs)
    readable.extend(runtime_files)
    read = " ".join(f"(subpath {json.dumps(str(path))})" for path in (*system, *readable))
    write = f"(subpath {json.dumps(str(writable))}) (literal \"/dev/null\")"
    metadata_paths = [candidate, frozen_source, writable, *runtime_roots, *runtime_dirs, *runtime_files]
    parents = " ".join(f"(literal {json.dumps(str(path))})" for path in
                       (item for base in metadata_paths for item in (base, *base.parents)))
    devices = ' '.join(f'(literal "/dev/{name}")' for name in ("null", "zero", "random", "urandom"))
    metadata = '(literal "/var/select/developer_dir")'
    return ("(version 1)(deny default)(allow process-exec process-fork)(allow sysctl-read)"
            f"(allow file-read* {metadata} {parents} {read} {devices})"
            f"(allow file-write* {write})")


def _seatbelt_runtime_paths(executables: tuple[Path, ...] | list[Path]) -> tuple[list[Path], list[Path], list[Path]]:
    """Resolve only the configured tools' runtime roots and Mach-O shared libraries."""
    roots: set[Path] = set()
    directories: set[Path] = set()
    files: set[Path] = set()
    pending = [(Path(path), True) for path in executables]
    visited: set[Path] = set()
    otool = "/usr/bin/otool"
    while pending and len(visited) < 128:
        path, include_root = pending.pop()
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            resolved = path.absolute()
        if resolved in visited:
            continue
        visited.add(resolved)
        files.update((path.absolute(), resolved))
        prefix = resolved.parts
        if include_root and "Cellar" in prefix:
            index = prefix.index("Cellar")
            if len(prefix) > index + 2:
                roots.add(Path(*prefix[:index + 3]))
        # A configured executable may be a trusted Homebrew script wrapper.
        try:
            with resolved.open("rb") as handle:
                first = handle.readline(4096)
            if first.startswith(b"#!"):
                shebang = shlex.split(first[2:].decode("utf-8", errors="replace").strip())
                interpreter = shebang[0]
                if Path(interpreter).name == "env" and len(shebang) > 1:
                    index = 2 if shebang[1] == "-S" else 1
                    if len(shebang) > index:
                        interpreter = shutil.which(shebang[index], path=
                                                   "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin") or ""
                if interpreter.startswith("/"):
                    pending.append((Path(interpreter), True))
        except (OSError, ValueError, IndexError):
            pass
        if not Path(otool).is_file() or not resolved.is_file():
            continue
        try:
            result = subprocess.run([otool, "-L", str(resolved)], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    text=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        for line in result.stdout.splitlines()[1:]:
            dependency = line.strip().split(" (compatibility version", 1)[0]
            if not dependency.startswith("/"):
                continue
            dependency_path = Path(dependency)
            # System libraries are already readable through the fixed system roots.
            if str(dependency_path).startswith(("/System/Library/", "/usr/lib/")):
                continue
            files.add(dependency_path)
            directories.add(dependency_path.parent)
            parts = dependency_path.parts
            opt_index = next((index for index, part in enumerate(parts) if part == "opt" and index >= 3), None)
            if opt_index is not None and len(parts) > opt_index + 1 and parts[opt_index + 1].startswith("openssl"):
                config = Path(*parts[:opt_index]) / "etc" / parts[opt_index + 1] / "openssl.cnf"
                if config.is_file():
                    files.add(config)
                    directories.add(config.parent)
            try:
                resolved_dependency = dependency_path.resolve(strict=True)
                directories.add(resolved_dependency.parent)
                pending.append((resolved_dependency, False))
            except OSError:
                pass
    if "/usr/bin/python3" in {str(Path(path)) for path in executables}:
        roots.add(Path("/Library/Developer/CommandLineTools/usr"))
    return sorted(roots), sorted(directories), sorted(files)


def _stop_test_process(proc: subprocess.Popen) -> None:
    """Stop a command and all descendants after timeout or completion."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        if proc.poll() is None:
            proc.kill()
    proc.wait(timeout=5)


def _seatbelt_command(argv: list[str], *, candidate: Path, frozen_source: Path, writable: Path,
                      timeout: int = _SEATBELT_TIMEOUT) -> subprocess.CompletedProcess:
    if not Path(_SEATBELT).is_file():
        raise RuntimeError("verification_unavailable: macOS sandbox-exec is unavailable")
    search_path = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"
    executable = candidate / argv[0] if "/" in argv[0] else shutil.which(argv[0], path=search_path)
    if not executable or not Path(executable).is_file():
        raise RuntimeError(f"verification_unavailable: test executable is unavailable: {argv[0]}")
    requested_executable = Path(executable).absolute()
    resolved_executable = requested_executable.resolve()
    command = [str(resolved_executable), *argv[1:]]
    policy = _seatbelt_policy(candidate, frozen_source, writable, [requested_executable, resolved_executable])
    env = {"PATH": search_path, "HOME": str(writable), "TMPDIR": str(writable),
           "LANG": "en_US.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    stdout_file = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen([_SEATBELT, "-p", policy, *command], cwd=candidate, env=env,
                                stdin=subprocess.DEVNULL, stdout=stdout_file, stderr=subprocess.STDOUT,
                                start_new_session=True, preexec_fn=_limit_test_file_size)
    except OSError as error:
        stdout_file.close()
        raise RuntimeError("verification_unavailable: macOS sandbox process could not start") from error
    try:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("verification_failed: sandboxed test timed out") from error
        finally:
            _stop_test_process(proc)
        stdout_file.seek(0)
        output = stdout_file.read(_SEATBELT_OUTPUT_LIMIT + 1)
    finally:
        stdout_file.close()
    if len(output) > _SEATBELT_OUTPUT_LIMIT:
        raise RuntimeError("verification_failed: sandboxed test exceeded the output limit")
    return subprocess.CompletedProcess(command, proc.returncode, output.decode("utf-8", errors="replace"), "")


def _limit_test_file_size() -> None:
    import resource
    resource.setrlimit(resource.RLIMIT_FSIZE, (_SEATBELT_OUTPUT_LIMIT, _SEATBELT_OUTPUT_LIMIT))


def _seatbelt_probe(candidate: Path, frozen_source: Path, writable: Path) -> None:
    """Prove required Seatbelt behavior before accepting any candidate test result."""
    probe_file = writable / "skillcraft-seatbelt-write-probe"
    denied_file = candidate / f".skillcraft-seatbelt-write-probe-{uuid.uuid4().hex}"
    out_of_scope = Path("/etc/passwd")
    writable.mkdir(mode=0o700, parents=True, exist_ok=True)
    good = _seatbelt_command(["/usr/bin/touch", str(probe_file)], candidate=candidate,
                             frozen_source=frozen_source, writable=writable)
    if good.returncode != 0 or not probe_file.is_file():
        raise RuntimeError("verification_unavailable: Seatbelt writable temp probe failed")
    denied = _seatbelt_command(["/usr/bin/touch", str(denied_file)], candidate=candidate,
                               frozen_source=frozen_source, writable=writable)
    if denied.returncode == 0 or denied_file.exists() or "Operation not permitted" not in denied.stdout:
        raise RuntimeError("verification_unavailable: Seatbelt did not enforce read-only candidate")
    denied_read = _seatbelt_command(["/bin/cat", str(out_of_scope)], candidate=candidate,
                                    frozen_source=frozen_source, writable=writable)
    if denied_read.returncode == 0 or "Operation not permitted" not in denied_read.stdout:
        raise RuntimeError("verification_unavailable: Seatbelt allowed an out-of-scope read")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
        network = _seatbelt_command(["/usr/bin/nc", "-z", "-G", "1", "127.0.0.1", str(port)],
                                    candidate=candidate, frozen_source=frozen_source, writable=writable, timeout=5)
    finally:
        listener.close()
    if network.returncode != 1:
        raise RuntimeError("verification_unavailable: Seatbelt network-denial probe did not observe a refusal")
    probe_file.unlink(missing_ok=True)


def _seatbelt_image(action: str, *args: str) -> None:
    try:
        subprocess.run(["/usr/bin/hdiutil", action, *args], stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"verification_unavailable: could not {action} the macOS scratch volume") from error


@contextmanager
def _seatbelt_scratch() -> Iterator[Path]:
    """Mount a fixed-size private volume and verify its capacity before granting writes."""
    root = Path(tempfile.mkdtemp(prefix="skillcraft-seatbelt-")).resolve()
    image, mount = root / "scratch.dmg", root / "volume"
    try:
        mount.mkdir(mode=0o700)
        _seatbelt_image("create", "-size", f"{_SEATBELT_SCRATCH_MIB}m", "-fs", "HFS+", "-type", "UDIF",
                        "-volname", "SkillCraft Scratch", "-nospotlight", "-quiet", str(image))
        _seatbelt_image("attach", "-nobrowse", "-noautoopen", "-mountpoint", str(mount), "-quiet", str(image))
        if not mount.is_mount():
            raise RuntimeError("verification_unavailable: macOS scratch volume did not mount")
        capacity = os.statvfs(mount)
        if not 0 < capacity.f_frsize * capacity.f_blocks <= _SEATBELT_SCRATCH_MIB * 1024 * 1024:
            raise RuntimeError("verification_unavailable: macOS scratch volume capacity is outside its limit")
        writable = mount / "tmp"
        writable.mkdir(mode=0o700)
        yield writable
    finally:
        # An interrupted attach can have mounted the volume before returning.
        if mount.is_mount():
            try:
                _seatbelt_image("detach", "-quiet", str(mount))
            except RuntimeError:
                _seatbelt_image("detach", "-force", "-quiet", str(mount))
        if mount.is_mount():
            raise RuntimeError("verification_unavailable: macOS scratch volume remains mounted")
        shutil.rmtree(root)


def _run_seatbelt_tests(candidate: Path, frozen_source: Path, allowed_tests: list[list[str]]) -> None:
    """Run argv vectors on macOS under default-deny Seatbelt with frozen inputs."""
    with _seatbelt_scratch() as writable:
        _seatbelt_probe(candidate, frozen_source, writable)
        for command in allowed_tests:
            vector = [_seatbelt_snapshot_arg(arg, candidate, frozen_source) for arg in command]
            result = _seatbelt_command(vector, candidate=candidate, frozen_source=frozen_source,
                                       writable=writable)
            if result.returncode:
                raise RuntimeError(f"verification_failed: sandboxed test exited {result.returncode}")


def _seatbelt_snapshot_arg(arg: str, candidate: Path, frozen_source: Path) -> str:
    """Expand placeholders and map paths using the legacy container mount names."""
    option, separator, path = arg.partition("=") if arg.startswith("-") else ("", "", arg)
    for mount, snapshot in (("/candidate", candidate), ("/verification", frozen_source)):
        if path == mount or path.startswith(mount + "/"):
            return f"{option}{separator}{snapshot}{path[len(mount):]}"
    return arg.replace("{candidate}", str(candidate)).replace("{verification}", str(frozen_source))


def verify_code(original: Path | None, candidate: Path, allowed_tests: list[list[str]], out: Path,
                *, allow_executable: bool = True, original_hash: str | None = None,
                candidate_hash: str | None = None, require_behavior: bool = False) -> bool:
    """Verify executable changes in isolation; preserve both input snapshots."""
    changed = _changed_files(original, candidate)
    requires_gate = any(
        Path(name).suffix.lower() not in SAFE_SUFFIXES
        or "scripts" in Path(name).parts
        or Path(name).name in EXECUTABLE_MANIFESTS
        or ((candidate / name).is_file() and (candidate / name).stat().st_mode & 0o111)
        for name in changed
    )
    if not requires_gate:
        return False
    if not allow_executable:
        raise ValueError("manual_apply_required: executable changes require explicit apply")
    if not isinstance(allowed_tests, list):
        raise ValueError("verification_required: executable changes need configured tests")
    syntax = builtin_syntax_tests(original, candidate) if sys_platform() == "darwin" else []
    syntax_only = require_behavior and not allowed_tests
    if syntax_only and not syntax:
        raise ValueError("behavioral_tests_required: configured trusted tests are required")
    if not allowed_tests and not syntax_only:
        raise ValueError("verification_required: executable changes need configured tests")
    output = Path(out)
    output.mkdir(parents=True, exist_ok=True)
    # The baseline is copied before tests, then mounted read-only as frozen verification input.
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
        _run_isolated_tests(staged_candidate.resolve(), frozen.resolve(), allowed_tests + syntax)
    if syntax_only:
        raise ValueError("behavioral_tests_required: built-in syntax checks passed, add an approved behavior test")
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


def _snapshot(source: Path, destination: Path) -> str:
    source = Path(source)
    _tree_hash(source)  # Validate the complete tree before copying it.
    shutil.copytree(source, destination, symlinks=False, copy_function=shutil.copy2)
    for root, dirs, files in os.walk(destination, topdown=False):
        for name in files:
            path = Path(root) / name
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
        directory = Path(root)
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return _tree_hash(destination)


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_recovery_record(record_path: Path | None, record: dict) -> None:
    """Atomically write and sync a learning recovery record."""
    if record_path is None:
        return
    destination = Path(record_path).absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink(destination, "record")
    payload = (json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        _fsync_directory(destination.parent)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _verify_exchange(source: Path, stage: Path, record: dict) -> None:
    try:
        displaced_matches = _matches_tree(stage, record["before_hash"], record.get("before_modes"))
    except (OSError, ValueError):
        displaced_matches = False
    if not displaced_matches:
        # Preserve either tree if an editor also touched the newly active copy.
        if not _matches_tree(source, record["after_hash"], record.get("after_modes")):
            raise RuntimeError(f"promotion_conflict: both trees changed; displaced tree is at {stage}")
        durable = _atomic_exchange(source, stage)
        detail = " (directory sync failed)" if durable is False else ""
        raise ValueError("source_hash_mismatch: a concurrent edit was restored after exchange" + detail)
    if not _matches_tree(source, record["after_hash"], record.get("after_modes")):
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


def recover_exchange(source: Path, record: dict, state: Path) -> bool:
    """Reconcile a recorded operation if its candidate is currently active."""
    source = Path(source).resolve(strict=True)
    stage = Path(record["exchange_stage"])
    if record["source"] != str(source) or not _valid_exchange_path(source, stage, state, "promotion"):
        raise ValueError("promotion_record_mismatch: record does not belong to this source")
    descriptor = _lock(state)
    try:
        if not _matches_tree(source, record["after_hash"], record.get("after_modes")):
            return False
        if stage.parent == source.parent and not stage.exists() and not stage.is_symlink():
            stage = _exchange_parent(source, state) / stage.name
            if not _matches_tree(stage, record["before_hash"], record.get("before_modes")):
                raise ValueError("promotion_archive_mismatch: archived exchange copy changed")
        _verify_exchange(source, stage, record)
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
                    before_write=None) -> dict:
    source, candidate, state = Path(source), Path(candidate), Path(state)
    for path, name in ((source, "source"), (candidate, "candidate")):
        _reject_symlink(path, name)
        if not path.is_dir():
            raise ValueError(f"{name} must be a directory: {path}")
    source, candidate = source.resolve(strict=True), candidate.resolve(strict=True)
    if source.resolve() == candidate.resolve():
        raise ValueError("source and candidate must be distinct directories")
    candidate_hash = _tree_hash(candidate)
    if expected_candidate_hash is not None and candidate_hash != expected_candidate_hash:
        raise ValueError("candidate_hash_mismatch: candidate differs from its verified fingerprint")
    before_hash = _tree_hash(source)
    if before_hash != expected_hash:
        raise ValueError("source_hash_mismatch: source changed since it was inspected")
    before_modes = tree_modes(source)
    candidate_modes = tree_modes(candidate)
    if expected_source_modes is not None and before_modes != expected_source_modes:
        raise ValueError("source_mode_mismatch: permissions changed since verification")
    if expected_candidate_modes is not None and candidate_modes != expected_candidate_modes:
        raise ValueError("candidate_mode_mismatch: permissions changed since verification")
    if before_write is not None:
        before_write()
    snapshots = state / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    suffix = f"{int(time.time())}-{uuid.uuid4().hex}"
    backup = snapshots / f"before-{before_hash}-{suffix}"
    candidate_snapshot = snapshots / f"candidate-{candidate_hash}-{suffix}"
    backup_hash = _snapshot(source, backup)
    if backup_hash != before_hash or tree_modes(backup) != before_modes:
        raise ValueError("source_hash_mismatch: backup differs from the verified source")
    if _snapshot(candidate, candidate_snapshot) != candidate_hash or tree_modes(candidate_snapshot) != candidate_modes:
        raise ValueError("candidate_hash_mismatch: candidate changed while snapshotting")
    _fsync_directory(snapshots)
    stage = _exchange_parent(source, state) / f".{source.name}.promotion-{uuid.uuid4().hex}"
    if _snapshot(candidate, stage) != candidate_hash or not _matches_tree(candidate, candidate_hash, candidate_modes):
        raise ValueError("candidate_hash_mismatch: candidate changed while staging")
    record = {"source": str(source), "before_hash": before_hash,
              "after_hash": candidate_hash, "before_modes": before_modes, "after_modes": candidate_modes,
              "backup": str(backup.resolve()),
              "backup_hash": backup_hash, "candidate_snapshot": str(candidate_snapshot.resolve()),
              "candidate_hash": candidate_hash, "exchange_stage": str(stage),
              "timestamp": time.time()}
    write_recovery_record(record_path, record)
    if not _matches_tree(stage, candidate_hash, candidate_modes):
        raise ValueError("candidate_hash_mismatch: staged copy changed before exchange")
    if not _matches_tree(source, before_hash, before_modes):
        raise ValueError("source_hash_mismatch: source changed before exchange")
    durable = _atomic_exchange(source, stage)
    _verify_exchange(source, stage, record)
    if durable is False:
        record["durability"] = "unknown"
    return record


def promote(source: Path, candidate: Path, expected_hash: str, state: Path, *,
            expected_candidate_hash: str | None = None,
            record_path: Path | None = None,
            expected_source_modes: str | None = None,
            expected_candidate_modes: str | None = None,
            before_write=None) -> dict:
    """Atomically exchange snapshots if source still matches its expected hash."""
    source, candidate, state = Path(source).absolute(), Path(candidate).absolute(), Path(state).absolute()
    descriptor = _lock(state)
    try:
        return _promote_locked(source, candidate, expected_hash, state, expected_candidate_hash, record_path,
                               expected_source_modes=expected_source_modes,
                               expected_candidate_modes=expected_candidate_modes, before_write=before_write)
    finally:
        os.close(descriptor)


def rollback(source: Path, record: dict, state: Path, *, record_path: Path | None = None) -> dict:
    """Restore a promoted snapshot only if the live source still matches the record."""
    source, state = Path(source).absolute(), Path(state).absolute()
    descriptor = _lock(state)
    try:
        if str(source.resolve()) != record.get("source"):
            raise ValueError("rollback_source_mismatch: record belongs to another source")
        _reject_symlink(source, "source")
        if not _matches_tree(source, record.get("after_hash"), record.get("after_modes")):
            raise ValueError("rollback_hash_mismatch: source changed after promotion")
        backup = Path(record.get("backup", ""))
        _reject_symlink(backup, "backup")
        backup_hash = _tree_hash(backup)
        if backup_hash != record.get("backup_hash") or (
                record.get("before_modes") is not None and tree_modes(backup) != record["before_modes"]):
            raise ValueError("rollback_backup_mismatch: backup snapshot changed")
        return _promote_locked(source, backup, record.get("after_hash", ""), state,
                               backup_hash, record_path,
                               expected_source_modes=record.get("after_modes"),
                               expected_candidate_modes=record.get("before_modes"))
    finally:
        os.close(descriptor)
