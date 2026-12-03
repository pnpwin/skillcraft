import tempfile
from subprocess import CompletedProcess
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import learning_promotion


class LearningPromotionSandbox(unittest.TestCase):
    def test_require_behavior_rejects_empty_configured_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "original"
            candidate = root / "candidate"
            original.mkdir()
            candidate.mkdir()
            (original / "runner.py").write_text("print('old')\n")
            (candidate / "runner.py").write_text("print('new')\n")
            with patch.object(learning_promotion, "sys_platform", return_value="darwin"), \
                    patch.object(learning_promotion, "_run_isolated_tests") as run:
                with self.assertRaisesRegex(ValueError, "behavioral_tests_required"):
                    learning_promotion.verify_code(original, candidate, [], root / "out", require_behavior=True)
            self.assertEqual(run.call_args.args[2], learning_promotion.builtin_syntax_tests(original, candidate))

    def test_changed_code_paths_lists_scripts_and_executable_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "original"
            candidate = root / "candidate"
            original.mkdir()
            candidate.mkdir()
            for name in ("tool.py", "data.json", "bin/custom"):
                path = original / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("old\n")
            (candidate / "tool.py").write_text("new\n")
            (candidate / "data.json").write_text("new\n")
            executable = candidate / "bin/custom"
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.write_text("new\n")
            executable.chmod(0o755)
            self.assertEqual(learning_promotion.changed_code_paths(original, candidate), ["bin/custom", "tool.py"])

    def test_darwin_dispatches_to_seatbelt_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp) / "candidate"
            frozen = Path(tmp) / "frozen"
            candidate.mkdir()
            frozen.mkdir()
            commands = [["python3", "{candidate}/check.py"]]
            with patch.object(learning_promotion, "sys_platform", return_value="darwin"), \
                    patch.object(learning_promotion, "_run_seatbelt_tests") as run:
                learning_promotion._run_isolated_tests(candidate, frozen, commands)
            run.assert_called_once_with(candidate, frozen, commands)

    def test_seatbelt_backend_substitutes_snapshot_roots_and_preserves_argv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate, frozen = root / "candidate", root / "frozen"
            candidate.mkdir()
            frozen.mkdir()
            command = ["python3", "{candidate}/check.py", "{verification}/baseline.txt"]
            with patch.object(learning_promotion, "_seatbelt_probe") as probe, \
                    patch.object(learning_promotion, "_seatbelt_command",
                                 return_value=CompletedProcess(command, 0, "", "")) as run:
                learning_promotion._run_seatbelt_tests(candidate, frozen, [command])
            probe.assert_called_once()
            actual = run.call_args.args[0]
            self.assertEqual(actual, ["python3", str(candidate / "check.py"), str(frozen / "baseline.txt")])

    def test_seatbelt_policy_is_default_deny_and_writes_only_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate, frozen, writable = (root / name for name in ("candidate", "frozen", "tmp"))
            for path in (candidate, frozen, writable):
                path.mkdir()
            policy = learning_promotion._seatbelt_policy(candidate, frozen, writable)
            self.assertIn("(deny default)", policy)
            self.assertIn(f'(allow file-write* (subpath "{writable.resolve()}")', policy)
            self.assertNotIn(f'(allow file-write* (subpath "{candidate.resolve()}")', policy)


if __name__ == "__main__":
    unittest.main()
