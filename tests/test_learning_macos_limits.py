from pathlib import Path
import resource
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from scripts import learning_macos_limits as limits
from scripts import learning_macos_verification as native


class CpuAccounting(unittest.TestCase):
    def monitor(self, numer, denom, status=0):
        def timebase(out):
            out.contents.numer = numer
            out.contents.denom = denom
            return status

        with patch.object(limits.ctypes, "CDLL") as library:
            library.return_value.mach_timebase_info.side_effect = timebase
            return limits.Monitor()

    def test_limit_counts_departed_and_waited_ticks_once(self):
        with tempfile.TemporaryDirectory() as scratch, patch.object(limits, "_MAX_CPU_NS", 80_000_000):
            for numer, denom, boundary in ((1, 1, 80_000_000), (125, 3, 1_920_000)):
                with self.subTest(numer=numer, denom=denom):
                    monitor = self.monitor(numer, denom)
                    active = {(1, 1): boundary - 1}
                    samples = [(active | {(2, 2): 1}, 0), (active, 1), (active, 2)]
                    with patch.object(limits, "_INTERVAL", 0), \
                            patch.object(monitor, "_exited", side_effect=[False, True, True]), \
                            patch.object(monitor, "_group", side_effect=samples):
                        monitor.wait(1, Path(scratch), 5)
                        with self.assertRaisesRegex(RuntimeError, "exceeded CPU time"):
                            monitor.wait(1, Path(scratch), 5)

    def test_invalid_timebase_prevents_monitor_creation(self):
        for args in ((0, 1), (1, 0), (1, 1, 1)):
            with self.subTest(args=args), self.assertRaisesRegex(RuntimeError, "verification_unavailable"):
                self.monitor(*args)


@unittest.skipUnless(sys.platform == "darwin", "requires native macOS process accounting")
class DarwinResourceLimits(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.candidate = self.root / "candidate"
        self.frozen = self.root / "frozen"
        self.candidate.mkdir()
        self.frozen.mkdir()
        self.deadline = patch.object(native, "_TIMEOUT", 5)
        self.deadline.start()
        self.addCleanup(self.deadline.stop)

    def verify(self, code):
        (self.candidate / "test.py").write_text(textwrap.dedent(code))
        native.run(self.candidate, self.frozen, [["python", "-B", "test.py"]])

    def test_group_process_limit(self):
        monitor = limits.Monitor()
        with patch.object(monitor, "_pids", return_value=[1, 2, 3]), patch.object(limits, "_MAX_PROCESSES", 2):
            with self.assertRaisesRegex(RuntimeError, "exceeded process count"):
                monitor._group(1)

    def test_total_resident_memory_limit(self):
        with patch.object(limits, "_MAX_RSS", 64 * 1024 * 1024):
            with self.assertRaisesRegex(RuntimeError, "exceeded resident memory"):
                self.verify("""
                    import time
                    data = bytearray(80 * 1024 * 1024)
                    data[::4096] = b'x' * (len(data) // 4096)
                    time.sleep(20)
                """)

    def test_cpu_limit(self):
        with patch.object(limits, "_MAX_CPU_NS", 80_000_000):
            with self.assertRaisesRegex(RuntimeError, "exceeded CPU time"):
                self.verify("""
                    import time
                    while time.process_time_ns() < 250_000_000:
                        pass
                    time.sleep(20)
                """)

    def test_aggregate_scratch_limit_after_quick_exit(self):
        with patch.object(limits, "_MAX_SCRATCH", 64 * 1024):
            with self.assertRaisesRegex(RuntimeError, "exceeded scratch space"):
                self.verify("""
                    from pathlib import Path
                    root = Path.home()
                    for name in ("first", "second"):
                        (root / name).write_bytes(bytes(40 * 1024))
                """)

    def test_scratch_does_not_follow_links(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "data").write_bytes(bytes(64 * 1024))
        (scratch / "directory-link").symlink_to(outside, target_is_directory=True)
        (scratch / "file-link").symlink_to(outside / "data")
        with patch.object(limits, "_MAX_SCRATCH", 8192):
            limits._check_scratch(scratch)
            (scratch / "sparse").touch()
            with (scratch / "sparse").open("r+b") as stream:
                stream.truncate(16384)
            with self.assertRaisesRegex(RuntimeError, "exceeded scratch space"):
                limits._check_scratch(scratch)

    def test_cleanup_on_success_failure_and_timeout(self):
        stop = limits.Monitor.stop
        observed = []

        def observe_and_stop(monitor, leader):
            observed.append(leader)
            stop(monitor, leader)

        with patch.object(limits.Monitor, "stop", observe_and_stop):
            self.verify("pass")
            with self.assertRaisesRegex(RuntimeError, "exited 7"):
                self.verify("raise SystemExit(7)")
            with patch.object(native, "_TIMEOUT", 0.2):
                with self.assertRaisesRegex(RuntimeError, "timed out"):
                    self.verify("import time; time.sleep(20)")
        self.assertEqual(len(observed), 3)
        monitor = limits.Monitor()
        for leader in observed:
            self.assertEqual(monitor._pids(limits._PROC_PGRP_ONLY, leader, 16), [])

    def test_without_python_waitid_keeps_the_exit_status_for_cleanup(self):
        # Python 3.11 and 3.12 on Darwin have no os.waitid wrapper.
        with patch.object(limits.os, "waitid", None, create=True):
            self.verify("pass")
            with self.assertRaisesRegex(RuntimeError, "exited 7"):
                self.verify("raise SystemExit(7)")
            with patch.object(native, "_TIMEOUT", 0.2):
                with self.assertRaisesRegex(RuntimeError, "timed out"):
                    self.verify("import time; time.sleep(20)")

    def test_missing_native_waitid_fails_before_launch(self):
        with patch.object(limits.os, "waitid", None, create=True), \
                patch.object(limits.ctypes, "CDLL", side_effect=OSError), \
                patch.object(native.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(RuntimeError, "verification_unavailable: macOS waitid"):
                self.verify("pass")
            launch.assert_not_called()

    def test_uid_fork_limit_applies_only_to_launched_command(self):
        owner_limits = resource.getrlimit(resource.RLIMIT_NPROC)
        fork_limit = limits.Monitor().fork_limit()
        self.assertGreater(fork_limit, 1)
        with patch.object(limits.Monitor, "fork_limit", return_value=fork_limit):
            self.verify(f"""
                import resource
                assert resource.getrlimit(resource.RLIMIT_NPROC) == ({fork_limit}, {fork_limit})
            """)
        self.assertEqual(resource.getrlimit(resource.RLIMIT_NPROC), owner_limits)


if __name__ == "__main__":
    unittest.main()
