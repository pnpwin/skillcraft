from pathlib import Path
import os
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from scripts import learning_macos_verification
from scripts.learning_promotion import _tree_hash, macos_verification_fingerprint, verify_code


@unittest.skipUnless(sys.platform == "darwin", "requires native macOS Seatbelt")
class MacOSLearningVerification(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.baseline = self.root / "source"
        self.candidate = self.root / "candidate"
        self.owner_home = self.root / "owner home"
        for path in (self.baseline, self.candidate, self.owner_home):
            path.mkdir()
        for path in (self.baseline, self.candidate):
            (path / "common.txt").write_text("shared snapshot fixture")
        (self.baseline / "test.py").write_text("# original\n")
        self.env = patch.dict(os.environ, {
            "HOME": str(self.owner_home), "SKILLCRAFT_SAMPLE_PRIVATE_ENV": "synthetic",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def verify(self, *commands):
        return verify_code(
            self.baseline, self.candidate, list(commands), self.root / "out",
            original_hash=_tree_hash(self.baseline), candidate_hash=_tree_hash(self.candidate),
        )

    def test_python_child_sees_only_sandbox_inputs_and_scratch(self):
        private_file = self.owner_home / "data"
        private_file.write_text("synthetic private data")
        candidate_script = self.candidate / "test.py"
        candidate_script.write_text(textwrap.dedent("""\
            import errno
            import os
            from pathlib import Path
            import socket
            import ssl
            assert ssl.OPENSSL_VERSION
            import sys
            import tempfile

            candidate, frozen, owner_file = map(Path, sys.argv[1:])
            scratch = Path(tempfile.gettempdir())
            assert Path.cwd() == candidate
            assert Path.home() == scratch
            assert scratch != owner_file.parent
            assert "SKILLCRAFT_SAMPLE_PRIVATE_ENV" not in os.environ
            assert (frozen / "test.py").read_text() == "# original\\n"
            assert (candidate / "test.py").is_file()
            (scratch / "ok").write_text("ok")

            def denied(action):
                try:
                    action()
                except OSError as exc:
                    assert exc.errno in (errno.EPERM, errno.EACCES, errno.EXDEV), exc
                else:
                    raise AssertionError("sandbox did not deny action")

            denied(owner_file.read_text)
            denied(lambda: (candidate / "test.py").write_text("tampered"))
            denied(lambda: (frozen / "test.py").write_text("tampered"))
            denied(lambda: (candidate / "test.py").chmod(0o600))
            denied(lambda: os.link(candidate / "test.py", scratch / "hardlink"))
            (scratch / "escape").symlink_to(owner_file)
            denied(lambda: (scratch / "escape").write_text("tampered"))

            def bind_network():
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))

            denied(bind_network)
            """))
        before = _tree_hash(self.candidate)
        self.assertTrue(self.verify(
            ["python", "-B", "test.py", "{candidate}", "{verification}", str(private_file)],
            ["cmp", "{candidate}/common.txt", "{verification}/common.txt"],
        ))
        self.assertEqual(private_file.read_text(), "synthetic private data")
        self.assertEqual(_tree_hash(self.candidate), before)

    def test_single_process_policy_denies_child_creation(self):
        (self.candidate / "test.py").write_text(textwrap.dedent("""\
            import errno
            import os
            import subprocess
            import sys

            argv = [sys.executable, "-B", "-c", "pass"]
            for launch in (lambda: subprocess.run(argv, check=True),
                           lambda: os.waitpid(os.posix_spawn(argv[0], argv, os.environ), 0)):
                try:
                    launch()
                except OSError as exc:
                    if exc.errno not in (errno.EPERM, errno.EACCES):
                        raise
                else:
                    raise AssertionError("an additional test process was allowed")
            """))
        self.assertTrue(self.verify(["python", "-B", "test.py"], ["python", "-B", "-c", "pass"]))

    def test_timeout_and_nonzero_fail_the_gate(self):
        (self.candidate / "test.py").write_text("raise SystemExit(7)\n")
        with self.assertRaisesRegex(RuntimeError, "isolated macOS test exited 7"):
            self.verify(["python", "-B", "test.py"])
        (self.candidate / "test.py").write_text("import time; time.sleep(20)\n")
        with patch.object(learning_macos_verification, "_TIMEOUT", 0.1):
            with self.assertRaisesRegex(RuntimeError, "isolated macOS test timed out"):
                self.verify(["python", "-B", "test.py"])

    def test_fingerprint_identifies_runtime_and_is_stable(self):
        commands = [["python", "-B", "test.py"], ["cmp", "a", "b"]]
        fingerprint = macos_verification_fingerprint(commands)
        self.assertEqual(fingerprint, macos_verification_fingerprint(commands))
        self.assertEqual(fingerprint["backend"], "macos-seatbelt")
        self.assertEqual(fingerprint["policy"], 2)
        self.assertEqual(fingerprint["python"]["launch_path"], sys.executable)
        self.assertTrue(all(len(item["sha256"]) == 64 for item in fingerprint["executables"]))
