"""Local, deny-by-default macOS verification for approved command vectors."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import sysconfig
import tempfile

from scripts.learning_macos_limits import Monitor


_SANDBOX = Path("/usr/bin/sandbox-exec")
_SHELL = Path("/bin/bash")
_SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
_SYSTEM_READ = (
    "/System/Library", "/System/Cryptexes/OS", "/usr/lib",
    "/private/var/db/dyld", "/Library/Apple/usr/lib",
)
_PYTHON_NAMES = {"python", "python3", f"python{sys.version_info.major}.{sys.version_info.minor}"}
_TIMEOUT = 600
_POLICY_VERSION = 2

# The launcher runs inside Seatbelt and only executes the approved argv. Hard
# limits apply across exec. Each command runs as a single session leader.
_LIMITS = (
    'ulimit -c 0 && ulimit -f 65536 && ulimit -n 128 && ulimit -t 600 && '
    'ulimit -u "$1" && shift && exec "$@"'
)


def _python_command(command: str) -> bool:
    return command in _PYTHON_NAMES or command == sys.executable


def _system_command(command: str) -> Path | None:
    path = Path(command)
    if path.parent == Path(".") and "/" not in command:
        found = shutil.which(command, path=_SYSTEM_PATH)
        return Path(found) if found else None
    if str(path.parent) in _SYSTEM_PATH.split(":") and path.is_file() and os.access(path, os.X_OK):
        return path
    return None


def _python_paths() -> tuple[set[Path], set[Path]]:
    # Never grant a candidate the owner's installed site-packages or user site.
    dirs = {Path(sysconfig.get_path("stdlib")).resolve()}
    files = {
        Path(sys.executable).resolve(), Path(sys.prefix, "pyvenv.cfg").resolve(),
        Path(sys.base_prefix, "Resources/Python.app/Contents/MacOS/Python").resolve(),
    }
    # A framework build puts the linked Python image next to the standard
    # library. Standalone builds use libpython under the configured LIBDIR.
    shared = sysconfig.get_config_var("LDLIBRARY")
    libdir = sysconfig.get_config_var("LIBDIR")
    if shared and libdir:
        files.add(Path(libdir, shared).resolve())
    files.add(Path(sys.base_prefix, "Python").resolve())
    # Frameworks installed by Homebrew link a few stdlib extensions to
    # shared libraries owned by other formulae.
    for prefix in (Path("/opt/homebrew"), Path("/usr/local")):
        if Path(sys.base_prefix).resolve().is_relative_to(prefix / "Cellar"):
            for formula in ("mpdecimal", "openssl@3", "openssl@4", "readline", "sqlite", "xz", "zstd"):
                # dyld opens the opt alias before reaching the Cellar file.
                for path in (prefix / "opt" / formula / "lib").glob("*.dylib"):
                    files.update((path, path.resolve()))
    return dirs, {file for file in files if file.is_file()}


def _stdlib_hash(root: Path) -> str:
    """Bind the check to the standard library, excluding third-party packages."""
    result = hashlib.sha256()
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in ("site-packages", "dist-packages"))
        for name in sorted(names):
            path = Path(folder, name)
            if path.is_symlink() or not path.is_file():
                continue
            result.update(os.fsencode(path.relative_to(root)) + b"\0")
            result.update(hashlib.sha256(path.read_bytes()).digest())
    return result.hexdigest()


def _identity(path: Path) -> dict:
    resolved = path.resolve()
    try:
        return {"path": str(resolved), "sha256": hashlib.sha256(resolved.read_bytes()).hexdigest()}
    except OSError:
        # Keep retry scheduling available. Execution still requires a runnable
        # sandbox and a successful test, with no fallback.
        return {"path": str(resolved), "unavailable": True}


def fingerprint(commands: list[list[str]]) -> dict:
    """Identify the native sandbox policy and host executables used by this gate."""
    command_names = {command[0] for command in commands}
    paths = {_SANDBOX, _SHELL}
    paths.update(path for name in command_names if (path := _system_command(name)) is not None
                 and not _python_command(name))
    result = {
        "backend": "macos-seatbelt",
        "policy": _POLICY_VERSION,
        "implementation": [_identity(file) for file in
                           (Path(__file__), Path(__file__).with_name("learning_macos_limits.py"))
                           if file.is_file()],
        "darwin": os.uname().release,
        "macos": platform.mac_ver()[0],
        "machine": os.uname().machine,
        "executables": [_identity(path) for path in sorted(paths)],
    }
    if any(_python_command(name) for name in command_names):
        dirs, files = _python_paths()
        result["python"] = {
            "version": sys.version,
            "launch_path": sys.executable,
            "stdlib": {str(path): _stdlib_hash(path) for path in sorted(dirs)},
            "runtime_files": [_identity(path) for path in sorted(files)],
        }
    return result


def _profile(candidate: Path, frozen: Path, scratch: Path, executable: Path,
             *, python: bool) -> tuple[str, list[str]]:
    # Keep path text outside the SBPL program so even unusual file names cannot
    # change the rules. Seatbelt matches the underlying filesystem paths.
    params = {}

    def path_rule(kind: str, path: Path) -> str:
        value = str(path)
        key = params.setdefault(value, f"PATH{len(params)}")
        return f'({kind} (param "{key}"))'

    exe = executable.resolve()
    dirs = {candidate, frozen, scratch, *(Path(path) for path in _SYSTEM_READ)}
    files = {
        Path("/"), exe, executable, _SHELL, Path("/bin/sh"),
        Path("/dev/null"), Path("/dev/urandom"), Path("/dev/random"),
    }
    programs = {exe, executable, _SHELL, Path("/bin/sh")}
    link_metadata = set()
    excluded = []
    if python:
        python_dirs, python_files = _python_paths()
        dirs.update(python_dirs)
        excluded = [path_rule("subpath", root / name) for root in sorted(python_dirs)
                    for name in ("site-packages", "dist-packages")]
        files.update(python_files)
        programs.update(path for path in python_files if path.name == "Python")
        # venv launchers can be a series of relative links followed by a
        # symlink to the base interpreter. The loader needs their metadata.
        link = executable
        while link.is_symlink():
            link = link.parent.resolve() / link.name
            link_metadata.add(link)
            link = link.parent / link.readlink()
            link_metadata.add(link)
            link_metadata.add(link.parent.resolve() / link.name)
    metadata = {parent for path in dirs | files | link_metadata for parent in path.parents}
    metadata.update(link_metadata)
    read = [path_rule("subpath", path) for path in sorted(dirs)]
    read.extend(path_rule("literal", path) for path in sorted(files))
    inspect = [path_rule("literal", path) for path in sorted(metadata)]
    execute = [path_rule("literal", path) for path in sorted(programs)]
    write = path_rule("subpath", scratch)
    profile = "\n".join((
        "(version 1)",
        "(deny default)",
        # A session leader cannot leave its own group. Do not allow it to
        # create descendants that could outlive the monitored command.
        "(deny process-fork)",
        f"(allow process-exec {' '.join(execute)})",
        f"(allow file-read-metadata {' '.join(inspect)})",
        f"(allow file-read* {' '.join(read)})",
        f"(allow file-write* {write})",
        f"(deny file-read* {' '.join(excluded)})" if excluded else "",
    ))
    return profile, [item for value, key in params.items() for item in ("-D", f"{key}={value}")]


def _command_executable(name: str, candidate: Path, frozen: Path) -> tuple[Path, bool]:
    if _python_command(name):
        return Path(sys.executable), True
    system = _system_command(name)
    if system is not None:
        return system, False
    if "/" in name:
        resolved = (candidate / name).resolve()
        if (resolved.is_relative_to(candidate) or resolved.is_relative_to(frozen)) \
                and resolved.is_file() and os.access(resolved, os.X_OK):
            return resolved, False
    raise RuntimeError("verification_unavailable: select a system command, SkillCraft Python, or an executable snapshot path")


def run(candidate: Path, frozen: Path, commands: list[list[str]]) -> None:
    """Run each command with read-only snapshots and a fresh writable scratch directory."""
    if not os.access(_SANDBOX, os.X_OK):
        raise RuntimeError("verification_unavailable: macOS sandbox-exec is unavailable")
    monitor = Monitor()
    for command in commands:
        vector = [part.replace("{candidate}", str(candidate)).replace("{verification}", str(frozen))
                  for part in command]
        executable, python = _command_executable(vector[0], candidate, frozen)
        with tempfile.TemporaryDirectory(prefix="scratch-", dir=candidate.parent) as temp:
            scratch = Path(temp).resolve()
            profile, parameters = _profile(candidate, frozen, scratch, executable, python=python)
            env = {
                "PATH": _SYSTEM_PATH, "HOME": str(scratch), "TMPDIR": str(scratch),
                "TMP": str(scratch), "TEMP": str(scratch), "LANG": "C",
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
            }
            fork_limit = monitor.fork_limit()
            try:
                process = subprocess.Popen(
                    [str(_SANDBOX), *parameters, "-p", profile, str(_SHELL), "--noprofile",
                     "--norc", "-c", _LIMITS, "skillcraft-verify", str(fork_limit), str(executable), *vector[1:]],
                    cwd=candidate, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True,
                )
            except OSError as exc:
                raise RuntimeError("verification_unavailable: could not start macOS sandbox-exec") from exc
            try:
                monitor.wait(process.pid, scratch, _TIMEOUT)
            finally:
                try:
                    monitor.stop(process.pid)
                finally:
                    status = process.wait(timeout=5)
            if status:
                raise RuntimeError(f"verification_failed: isolated macOS test exited {status}")
