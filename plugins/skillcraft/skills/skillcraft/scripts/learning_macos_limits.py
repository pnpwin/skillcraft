"""Hard per-process limits and sampled group limits for native macOS tests."""

from __future__ import annotations

import ctypes
import errno
import os
from pathlib import Path
import resource
import signal
import stat
import time


_MAX_PROCESSES = 128
_MAX_RSS = 1024 * 1024 * 1024
_MAX_CPU_NS = 600 * 1_000_000_000
_MAX_SCRATCH = 64 * 1024 * 1024
_MAX_ENTRIES = 8192
_MAX_DEPTH = 64
_INTERVAL = 0.1

# Native libproc constants and struct rusage_info_v1 from the Darwin SDK.
_PROC_PGRP_ONLY = 2
_PROC_RUID_ONLY = 5
_RUSAGE_INFO_V1 = 1


# Darwin sys/wait.h and sys/signal.h. Python before 3.13 does not
# expose waitid on macOS. WNOWAIT keeps the group ID reserved until stop().
_P_PID = 1
_WEXITED_NOHANG_NOWAIT = 0x04 | 0x01 | 0x20


class _Siginfo(ctypes.Structure):
    _fields_ = [
        ("signo", ctypes.c_int), ("error", ctypes.c_int), ("code", ctypes.c_int),
        ("pid", ctypes.c_int), ("uid", ctypes.c_uint), ("status", ctypes.c_int),
        ("addr", ctypes.c_void_p), ("value", ctypes.c_void_p), ("band", ctypes.c_long),
        ("padding", ctypes.c_ulong * 7),
    ]


class _Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


class _Rusage(ctypes.Structure):
    _fields_ = [
        ("uuid", ctypes.c_uint8 * 16),
        ("user_ticks", ctypes.c_uint64),
        ("system_ticks", ctypes.c_uint64),
        ("package_idle_wakeups", ctypes.c_uint64),
        ("interrupt_wakeups", ctypes.c_uint64),
        ("pageins", ctypes.c_uint64),
        ("wired_bytes", ctypes.c_uint64),
        ("resident_bytes", ctypes.c_uint64),
        ("physical_footprint", ctypes.c_uint64),
        ("start_abstime", ctypes.c_uint64),
        ("exit_abstime", ctypes.c_uint64),
        ("child_user_ticks", ctypes.c_uint64),
        ("child_system_ticks", ctypes.c_uint64),
        ("child_package_idle_wakeups", ctypes.c_uint64),
        ("child_interrupt_wakeups", ctypes.c_uint64),
        ("child_pageins", ctypes.c_uint64),
        ("child_elapsed_abstime", ctypes.c_uint64),
    ]


def _exceeded(resource_name: str) -> RuntimeError:
    return RuntimeError(f"verification_failed: isolated macOS test exceeded {resource_name} limit")


class Monitor:
    def __init__(self) -> None:
        self._native_waitid = None
        if not callable(getattr(os, "waitid", None)):
            try:
                self._native_waitid = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True).waitid
                self._native_waitid.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.POINTER(_Siginfo), ctypes.c_int]
                self._native_waitid.restype = ctypes.c_int
            except (OSError, AttributeError) as exc:
                raise RuntimeError("verification_unavailable: macOS waitid is unavailable; use Python 3.13+") from exc
        try:
            timebase_info = ctypes.CDLL("/usr/lib/libSystem.B.dylib").mach_timebase_info
            timebase_info.argtypes = [ctypes.POINTER(_Timebase)]
            timebase_info.restype = ctypes.c_int
            scale = _Timebase()
            if timebase_info(ctypes.pointer(scale)) or not scale.numer or not scale.denom:
                raise RuntimeError("verification_unavailable: macOS CPU timebase is unavailable")
            # proc_pid_rusage counts Mach ticks. Convert the limit once so all
            # samples, including reaped children, add up without rounding.
            self._max_cpu_ticks = _MAX_CPU_NS * scale.denom // scale.numer
            libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            self._list = libproc.proc_listpids
            self._list.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]
            self._list.restype = ctypes.c_int
            self._rusage = libproc.proc_pid_rusage
            self._rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
            self._rusage.restype = ctypes.c_int
        except (OSError, AttributeError) as exc:
            raise RuntimeError("verification_unavailable: macOS process accounting is unavailable") from exc

    def _pids(self, selector: int, value: int, capacity: int) -> list[int]:
        buf = (ctypes.c_int * capacity)()
        ctypes.set_errno(0)
        size = self._list(selector, value, buf, ctypes.sizeof(buf))
        if size < 0 or (size == 0 and ctypes.get_errno()):
            raise RuntimeError("verification_unavailable: macOS process accounting failed")
        return [pid for pid in buf[:size // ctypes.sizeof(ctypes.c_int)] if pid]

    def fork_limit(self) -> int:
        """Return the hard RLIMIT_NPROC for the launcher, including the owner's existing processes."""
        user = os.getuid()
        ctypes.set_errno(0)
        estimate = self._list(_PROC_RUID_ONLY, user, None, 0)
        if estimate <= 0:
            raise RuntimeError("verification_unavailable: could not count macOS owner processes")
        capacity = estimate // ctypes.sizeof(ctypes.c_int) + _MAX_PROCESSES
        existing = self._pids(_PROC_RUID_ONLY, user, capacity)
        if os.getpid() not in existing or len(existing) >= capacity:
            raise RuntimeError("verification_unavailable: could not count macOS owner processes")
        soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
        ceilings = [value for value in (soft, hard) if value != resource.RLIM_INFINITY]
        # RLIMIT_NPROC is set in the test child. Other processes retain their
        # own limits, even though the kernel counts across its real UID.
        return min(len(existing) + _MAX_PROCESSES, *ceilings) if ceilings else len(existing) + _MAX_PROCESSES

    def _group(self, pgid: int) -> tuple[dict[tuple[int, int], int], int]:
        pids = self._pids(_PROC_PGRP_ONLY, pgid, _MAX_PROCESSES + 32)
        if len(pids) > _MAX_PROCESSES:
            raise _exceeded("process count")
        peak_sample = waited_cpu = 0
        own_cpu = {}
        for pid in pids:
            sample = _Rusage()
            ctypes.set_errno(0)
            if self._rusage(pid, _RUSAGE_INFO_V1, ctypes.byref(sample)):
                if ctypes.get_errno() in (errno.ESRCH, errno.ENOENT):
                    continue
                raise RuntimeError("verification_unavailable: macOS test process accounting failed")
            try:
                if os.getpgid(pid) != pgid:
                    continue
            except ProcessLookupError:
                continue
            peak_sample += sample.resident_bytes
            waited_cpu += sample.child_user_ticks + sample.child_system_ticks
            own_cpu[(pid, sample.start_abstime)] = sample.user_ticks + sample.system_ticks
        if peak_sample > _MAX_RSS:
            raise _exceeded("resident memory")
        return own_cpu, waited_cpu

    def _exited(self, leader: int) -> bool:
        """Observe exit without reaping the leader or consuming its return code."""
        if self._native_waitid is None:
            return os.waitid(os.P_PID, leader, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        while True:
            info = _Siginfo()
            if self._native_waitid(_P_PID, leader, ctypes.byref(info), _WEXITED_NOHANG_NOWAIT) == 0:
                return info.pid == leader
            if ctypes.get_errno() != errno.EINTR:
                raise RuntimeError("verification_unavailable: macOS waitid failed")

    def stop(self, leader: int) -> None:
        """Kill the group while its leader still reserves the process group ID."""
        try:
            os.killpg(leader, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            # Darwin can return EPERM for a group containing just its zombie
            # leader. An error involving any live group member still fails.
            if not self._exited(leader) or any(pid != leader for pid in self._pids(_PROC_PGRP_ONLY, leader, 2)):
                raise RuntimeError("verification_failed: could not stop isolated macOS test group") from exc

    def wait(self, leader: int, scratch: Path, timeout: float) -> None:
        """Observe the test until leader exit, leaving it unreaped for group cleanup."""
        deadline = time.monotonic() + timeout
        previous_cpu: dict[tuple[int, int], int] = {}
        departed_cpu = 0
        while True:
            exited = self._exited(leader)
            sampled_cpu, waited_cpu = self._group(leader)
            departed_cpu += sum(cpu for process, cpu in previous_cpu.items() if process not in sampled_cpu)
            active_cpu = sum(sampled_cpu.values())
            # Reaped descendants can already appear in both totals. Taking
            # their maximum avoids counting CPU twice and recovers some work
            # by short-lived processes that were not present in a sample.
            if active_cpu + max(departed_cpu, waited_cpu) > self._max_cpu_ticks:
                raise _exceeded("CPU time")
            previous_cpu = sampled_cpu
            _check_scratch(scratch)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("verification_failed: isolated macOS test timed out")
            if exited:
                return
            time.sleep(min(_INTERVAL, remaining))


def _check_scratch(scratch: Path) -> None:
    entries = size = 0
    open_directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def scan(directory: int, depth: int) -> None:
        nonlocal entries, size
        if depth > _MAX_DEPTH:
            raise _exceeded("scratch directory depth")
        with os.scandir(directory) as listing:
            for entry in listing:
                entries += 1
                if entries > _MAX_ENTRIES:
                    raise _exceeded("scratch entry count")
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    size += max(info.st_size, info.st_blocks * 512)
                    if size > _MAX_SCRATCH:
                        raise _exceeded("scratch space")
                elif stat.S_ISDIR(info.st_mode):
                    # Resolve relative to the open directory and refuse a
                    # symlink even if the entry changed after stat.
                    try:
                        child = os.open(entry.name, open_directory, dir_fd=directory)
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    except OSError as exc:
                        if exc.errno == errno.ELOOP:
                            continue
                        raise
                    try:
                        scan(child, depth + 1)
                    finally:
                        os.close(child)

    try:
        root = os.open(scratch, open_directory)
        try:
            scan(root, 0)
        finally:
            os.close(root)
    except OSError as exc:
        raise RuntimeError("verification_failed: could not measure isolated macOS scratch usage") from exc
