from pathlib import Path
import resource
import sys
import time
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from scripts import learning_macos_limits as limits
from scripts import learning_macos_verification as native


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
        # Keep the actual UID hard cap in place with normal headroom so the
        # deliberately smaller sampled test limit is the one that rejects.
        fork_limit = limits.Monitor().fork_limit()
        with patch.object(limits, "_MAX_PROCESSES", 2), \
                patch.object(limits.Monitor, "fork_limit", return_value=fork_limit):
            with self.assertRaisesRegex(RuntimeError, "exceeded process count"):
                self.verify("""
                    import subprocess, sys, time
                    children = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
                                for _ in range(2)]
                    time.sleep(20)
                """)

    def test_total_resident_memory_limit(self):
        with patch.object(limits, "_MAX_RSS", 100 * 1024 * 1024):
            with self.assertRaisesRegex(RuntimeError, "exceeded resident memory"):
                self.verify("""
                    import subprocess, sys, time
                    program = ("import time; data = bytearray(55 * 1024 * 1024); "
                               "data[::4096] = b'x' * (len(data) // 4096); time.sleep(20)")
                    children = [subprocess.Popen([sys.executable, "-c", program]) for _ in range(2)]
                    time.sleep(20)
                """)

    def test_cpu_limit(self):
        with patch.object(limits, "_MAX_CPU_NS", 80_000_000):
            with self.assertRaisesRegex(RuntimeError, "exceeded CPU time"):
                self.verify("""
                    while True:
                        pass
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

    def test_group_cleanup_with_exited_leader(self):
        stop = limits.Monitor.stop
        observed = []

        def observe_and_stop(monitor, leader):
            observed.append((leader, monitor._pids(limits._PROC_PGRP_ONLY, leader, 16)))
            stop(monitor, leader)

        with patch.object(limits.Monitor, "stop", observe_and_stop):
            self.verify("""
                import subprocess, sys
                subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
            """)
        (leader, live_group), = observed
        self.assertTrue(any(pid != leader for pid in live_group))
        monitor = limits.Monitor()
        deadline = time.monotonic() + 2
        while monitor._pids(limits._PROC_PGRP_ONLY, leader, 16):
            if time.monotonic() >= deadline:
                self.fail("verification left a process in its group")
            time.sleep(0.01)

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
