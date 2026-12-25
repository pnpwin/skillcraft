import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

RELEASE_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release.py"
spec = importlib.util.spec_from_file_location("skillcraft_release", RELEASE_SCRIPT)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
MOCK_GH = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

_, resource, action, tag, *args = sys.argv
assert resource == "release"
assert args[:2] == ["--repo", "test/skillcraft"]
state = Path(os.environ["TEST_GITHUB_RELEASES"]) / tag
if action == "view":
    if not state.exists():
        sys.exit("release not found")
    print(state.read_text())
elif action == "edit":
    assert args[2:] == ["--latest"] and state.exists()
    (state.parent.parent / "latest").write_text(tag)
else:
    assert action == "create" and "--verify-tag" in args and "--latest=false" in args
    if os.environ.get("TEST_RELEASE_FAILURE"):
        sys.exit("Simulated GitHub failure")
    with state.open("x") as output:
        json.dump({"tagName": tag, "isDraft": False, "isPrerelease": False}, output)
"""


class SkillCraftReleaseTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.origin = root / "origin.git"
        self.repo = root / "work"
        self.state = root / "releases"
        self.state.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(MOCK_GH)
        gh.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "TEST_GITHUB_RELEASES": str(self.state),
            "GIT_AUTHOR_NAME": "Release tests",
            "GIT_AUTHOR_EMAIL": "release@example.test",
            "GIT_COMMITTER_NAME": "Release tests",
            "GIT_COMMITTER_EMAIL": "release@example.test",
        }
        self.restore_env = patch.dict(os.environ, self.env)
        self.restore_env.start()
        self.addCleanup(self.restore_env.stop)
        self.exec("git", "init", "--bare", "--initial-branch=main", str(self.origin), cwd=root)
        self.repo.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "core.autocrlf", "false")
        self.git("remote", "add", "origin", str(self.origin))
        self.versions("0.1.0")
        self.base = self.commit("Baseline")
        self.git("push", "origin", "main")

    def exec(self, *args, cwd=None, check=True):
        return subprocess.run(
            args, cwd=cwd or self.repo, env=self.env, text=True, capture_output=True, check=check,
        )

    def git(self, *args, cwd=None):
        return self.exec("git", *args, cwd=cwd).stdout.strip()

    def cli(self, *args, check=True):
        return self.exec(sys.executable, "-B", str(RELEASE_SCRIPT), *args, check=check)

    def versions(self, version):
        for path in release.MANIFESTS:
            manifest = self.repo / path
            manifest.parent.mkdir(parents=True, exist_ok=True)
            data = {"name": "skillcraft", "version": version}
            content = json.dumps(data, indent=2) + "\n"
            if path.endswith(".yaml"):
                content = f"name: skillcraft\nversion: {version}\n"
            manifest.write_text(content)

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def push(self, message="Content update"):
        head = self.commit(message)
        self.git("push", "origin", "main")
        return head

    def publish(self, before, head, run_number=1, *, check=True):
        self.git("checkout", "--detach", head)
        return self.cli("publish", before, head, "test/skillcraft", str(run_number), check=check)

    def verify_latest(self, tag):
        self.cli("latest", "test/skillcraft")
        self.assertEqual((self.state.parent / "latest").read_text(), tag)

    def remote(self, ref):
        return self.git("rev-parse", ref, cwd=self.origin)

    def tags(self):
        return self.git("tag", "--list", cwd=self.origin).splitlines()

    def test_check_and_bump_validate_all_manifests(self):
        failed = self.cli("check", self.base, "HEAD", check=False)
        self.assertIn("Expected SkillCraft 0.1.1", failed.stderr)
        self.assertEqual(self.cli("bump", self.base).stdout.strip(), "0.1.1")
        self.assertEqual(set(self.git("diff", "--name-only").splitlines()), set(release.MANIFESTS))
        self.commit("Versioned data")
        self.assertEqual(self.cli("check", self.base, "HEAD").stdout.strip(), "0.1.1")
        manifest = self.repo / release.MANIFESTS[0]
        manifest.write_text(manifest.read_text().replace("0.1.1", "0.1.2"))
        self.commit("Mismatched manifests")
        failed = self.cli("check", self.base, "HEAD", check=False)
        self.assertIn("SkillCraft manifests disagree", failed.stderr)

    def start_series(self, patch=46):
        self.versions(f"0.1.{patch - 1}")
        self.base = self.push("Earlier patch")
        self.versions(f"0.1.{patch}")
        previous = self.push("Last patch before transition")
        self.assertEqual(self.cli("bump", previous, "--start-0.2").stdout.strip(), "0.2.0")
        head = self.push("Start 0.2")
        self.assertEqual(self.cli("check", previous, head).stdout.strip(), "0.2.0")
        return previous, head

    def test_explicit_transition_then_normal_patch_and_late_retry(self):
        previous, transition = self.start_series()
        self.assertEqual(self.git("show", f"{transition}:.github/skillcraft-0.2.0-run"), "47")
        self.assertEqual(self.cli("bump", transition).stdout.strip(), "0.2.1")
        patch_head = self.push()
        self.assertEqual(self.cli("check", transition, patch_head).stdout.strip(), "0.2.1")
        self.assertEqual(set(self.git("diff", "--name-only", transition, patch_head).splitlines()),
                         set(release.MANIFESTS))
        self.publish(transition, patch_head, 48)
        self.verify_latest("v0.2.1")
        self.publish(previous, transition, 47)
        self.publish(previous, transition, 47)
        self.publish(self.base, previous, 46)
        self.assertEqual(self.remote("v0.1.46"), previous)
        self.assertEqual(self.remote("v0.2.0"), transition)
        self.assertEqual(self.remote("v0.2.1"), patch_head)
        self.assertEqual(self.tags(), ["v0.1.46", "v0.2.0", "v0.2.1"])
        self.assertEqual(sorted(path.name for path in self.state.iterdir()), self.tags())
        self.verify_latest("v0.2.1")

    def test_shifted_transition_and_two_direct_pushes_in_reverse_order(self):
        previous, transition = self.start_series(47)
        self.assertEqual(self.git("show", f"{transition}:.github/skillcraft-0.2.0-run"), "48")
        first = self.push()
        second = self.push()
        self.publish(first, second, 50)
        self.publish(transition, first, 49)
        self.publish(previous, transition, 48)
        self.publish(transition, first, 49)
        self.assertEqual(self.remote("v0.2.0"), transition)
        self.assertEqual(self.remote("v0.2.1^"), first)
        self.assertEqual(self.remote("v0.2.2^"), second)
        self.assertEqual(self.remote("main"), self.remote("v0.2.2"))
        self.verify_latest("v0.2.2")

    def test_rejects_transition_on_wrong_run_and_conflicting_tag(self):
        previous, transition = self.start_series()
        for number in (46, 48):
            failed = self.publish(previous, transition, number, check=False)
            self.assertIn("run 47", failed.stderr)
        self.assertEqual(self.tags(), [])
        self.git("push", "origin", f"{previous}:refs/tags/v0.2.0")
        failed = self.publish(previous, transition, 47, check=False)
        self.assertIn("does not match main update", failed.stderr)
        self.assertEqual(self.remote("v0.2.0"), previous)
        self.assertFalse(list(self.state.iterdir()))

    def test_transition_requires_correct_run_file_and_matching_manifests(self):
        self.versions("0.1.46")
        previous = self.push()
        self.versions("0.2.0")
        marker = self.repo / ".github/skillcraft-0.2.0-run"
        marker.parent.mkdir()
        for text in (None, "0", "048", "48", "47"):
            with self.subTest(text=text):
                if text is not None:
                    marker.write_text(text + "\n")
                if text == "47":
                    (self.repo / release.MANIFESTS[-1]).write_text("version: 0.1.47\n")
                bad = self.push("Invalid transition")
                self.assertEqual(self.cli("check", previous, bad, check=False).returncode, 1)
                self.assertEqual(self.publish(previous, bad, 47, check=False).returncode, 1)
                self.git("checkout", "main")
        self.assertEqual(self.tags(), [])
        self.assertFalse(list(self.state.iterdir()))

    def test_rejects_skipped_versions_even_with_spare_run_numbers(self):
        self.versions("0.1.2")
        event = self.push()
        self.assertEqual(self.cli("check", self.base, event, check=False).returncode, 1)
        self.assertEqual(self.publish(self.base, event, 3, check=False).returncode, 1)
        self.assertEqual(self.tags(), [])

    def test_rejects_second_transition_and_changed_run_number(self):
        _, transition = self.start_series()
        self.assertEqual(self.cli("bump", transition, "--start-0.2", check=False).returncode, 1)
        for version, number in (("0.3.0", 48), ("0.1.47", 47), ("0.2.2", 47), ("0.2.1", 48)):
            with self.subTest(version=version):
                self.versions(version)
                (self.repo / ".github/skillcraft-0.2.0-run").write_text(f"{number}\n")
                bad = self.push("Unexpected version or changed counter")
                self.assertEqual(self.cli("check", transition, bad, check=False).returncode, 1)
                self.assertEqual(self.publish(transition, bad, 49, check=False).returncode, 1)
                self.git("checkout", "main")
        self.assertEqual(self.tags(), [])
        self.assertFalse(list(self.state.iterdir()))

    def test_patch_preserves_the_exact_run_file(self):
        _, transition = self.start_series()
        self.versions("0.2.1")
        for data in (b"47", b"47\r\n"):
            with self.subTest(data=data):
                (self.repo / ".github/skillcraft-0.2.0-run").write_bytes(data)
                bad = self.push("Changed run file formatting")
                self.assertEqual(self.cli("check", transition, bad, check=False).returncode, 1)
                self.assertEqual(self.publish(transition, bad, 48, check=False).returncode, 1)
                self.git("checkout", "main")
        self.assertEqual(self.tags(), [])

    def test_transition_writes_only_in_the_checkout(self):
        (self.repo / ".github").symlink_to(self.state, target_is_directory=True)
        failed = self.cli("bump", self.base, "--start-0.2", check=False)
        self.assertIn("Expected a regular file", failed.stderr)
        self.assertFalse(list(self.state.iterdir()))
        self.assertEqual(self.git("diff", "--name-only"), "")

    def test_versioned_push_releases_event_commit_after_main_moves(self):
        self.versions("0.1.1")
        event = self.push()
        self.versions("0.1.2")
        newer = self.push()
        self.publish(self.base, event)
        self.publish(event, newer, 2)
        self.publish(self.base, event)
        self.assertEqual(self.remote("main"), newer)
        self.assertEqual(self.remote("v0.1.1"), event)
        self.assertEqual(self.remote("v0.1.2"), newer)
        self.assertEqual(self.tags(), ["v0.1.1", "v0.1.2"])
        self.assertEqual(sorted(path.name for path in self.state.iterdir()), self.tags())

    def test_direct_push_bumps_main_and_rerun_recovers_failed_release(self):
        event = self.push()
        self.env["TEST_RELEASE_FAILURE"] = "1"
        failed = self.publish(self.base, event, check=False)
        self.assertIn("Simulated GitHub failure", failed.stderr)
        self.assertEqual(self.remote("main"), self.remote("v0.1.1"))
        self.assertEqual(self.remote("main^"), event)
        self.assertEqual(self.cli("check", event, "origin/main").stdout.strip(), "0.1.1")
        self.assertFalse(list(self.state.iterdir()))
        self.git("checkout", "-B", "main", "origin/main")
        self.versions("0.1.2")
        newer = self.push()
        self.env.pop("TEST_RELEASE_FAILURE")
        self.publish(self.base, event)
        self.assertTrue((self.state / "v0.1.1").is_file())
        self.assertEqual(self.remote("main"), newer)

    def test_two_direct_pushes_release_in_reverse_order(self):
        event = self.push()
        newer = self.push()

        self.publish(event, newer, 2)
        newest_release = self.remote("main")
        self.assertEqual(newest_release, self.remote("v0.1.2"))
        self.assertEqual(self.remote("v0.1.2^"), newer)
        self.assertEqual(self.cli("check", event, newer, check=False).returncode, 1)
        self.verify_latest("v0.1.2")

        self.publish(self.base, event)
        first_release = self.remote("v0.1.1")
        self.assertEqual(self.remote("v0.1.1^"), event)
        self.assertEqual(self.remote("main"), newest_release)
        self.assertEqual(self.tags(), ["v0.1.1", "v0.1.2"])
        self.assertEqual(sorted(path.name for path in self.state.iterdir()), self.tags())
        self.verify_latest("v0.1.2")

        self.publish(self.base, event)
        self.publish(event, newer, 2)
        self.assertEqual(self.remote("v0.1.1"), first_release)
        self.assertEqual(self.remote("main"), newest_release)
        self.verify_latest("v0.1.2")

    def test_competing_premerged_bumps_release_each_push_version(self):
        self.versions("0.1.1")
        event = self.push()
        newer = self.push()
        self.publish(event, newer, 2)
        self.publish(self.base, event)
        self.assertEqual(self.remote("v0.1.1"), event)
        self.assertEqual(self.remote("main"), self.remote("v0.1.2"))
        self.assertEqual(self.remote("v0.1.2^"), newer)
        self.verify_latest("v0.1.2")

    def test_rejects_conflicting_tag(self):
        self.versions("0.1.1")
        event = self.push()
        self.git("push", "origin", f"{self.base}:refs/tags/v0.1.1")
        failed = self.publish(self.base, event, check=False)
        self.assertIn("does not match main update", failed.stderr)
        self.assertEqual(self.remote("v0.1.1"), self.base)
        self.assertFalse(list(self.state.iterdir()))

    def test_rejects_nonsequential_version(self):
        self.versions("0.1.2")
        event = self.push()
        self.assertIn("Expected SkillCraft 0.1.1", self.publish(self.base, event, check=False).stderr)
        self.assertEqual(self.remote("main"), event)
        self.assertEqual(self.tags(), [])

    def test_atomic_push_does_not_tag_when_branch_rules_reject(self):
        event = self.push()
        hook = self.origin / "hooks" / "update"
        hook.write_text('#!/bin/sh\n[ "$1" != refs/heads/main ]\n')
        hook.chmod(0o755)
        failed = self.publish(self.base, event, check=False)
        self.assertIn("Git rejected appending the version commit for v0.1.1", failed.stderr)
        self.assertEqual(self.remote("main"), event)
        self.assertEqual(self.tags(), [])

    def test_atomic_push_preserves_newer_main_in_a_race(self):
        event = self.push()
        clone = self.repo.parent / "concurrent"
        self.git("clone", str(self.origin), str(clone))
        self.git("commit", "--allow-empty", "-m", "Concurrent push", cwd=clone)
        newer = self.git("rev-parse", "HEAD", cwd=clone)
        self.git("checkout", "--detach", event)
        create_version_commit = release.create_version_commit

        def create_then_advance_main(head, version):
            commit = create_version_commit(head, version)
            self.git("push", "origin", "main", cwd=clone)
            return commit

        with contextlib.chdir(self.repo), patch.object(
            release, "create_version_commit", side_effect=create_then_advance_main,
        ):
            release.publish(self.base, event, "test/skillcraft", 1)
        self.assertEqual(self.remote("main"), newer)
        self.assertEqual(self.remote("v0.1.1^"), event)
        self.assertEqual(self.tags(), ["v0.1.1"])
        self.cli("latest", "test/skillcraft")
        self.assertFalse((self.state.parent / "latest").exists())

    def test_lease_rejects_rewound_main_even_if_push_would_be_fast_forward(self):
        event = self.push()
        self.git("checkout", "--detach", event)
        create_version_commit = release.create_version_commit

        def create_then_rewind_main(head, version):
            commit = create_version_commit(head, version)
            self.git("push", "origin", f"+{self.base}:refs/heads/main")
            return commit

        with contextlib.chdir(self.repo), patch.object(
            release, "create_version_commit", side_effect=create_then_rewind_main,
        ):
            with self.assertRaisesRegex(release.ReleaseError, "outside the current main history"):
                release.publish(self.base, event, "test/skillcraft", 1)
        self.assertEqual(self.remote("main"), self.base)
        self.assertEqual(self.tags(), [])

    def test_version_commit_is_deterministic_without_changing_the_index(self):
        event = self.push()
        with contextlib.chdir(self.repo):
            first = release.create_version_commit(event, "0.1.1")
            with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2030-01-01T00:00:00Z"}):
                second = release.create_version_commit(event, "0.1.1")
            self.assertEqual(first, second)
            self.assertEqual(release.resolve("HEAD"), event)
            self.assertEqual(release.git("status", "--porcelain"), "")

    def test_version_commit_preserves_manifest_formatting_and_nested_version(self):
        manifest, _, yaml_manifest = release.MANIFESTS
        json_bytes = b'{ "example": {"version":"0.1.0"},\r\n"version" : "0.1.0" }\r\n'
        yaml_bytes = b'name: skillcraft\r\nversion: 0.1.0 # package release\r\n'
        (self.repo / manifest).write_bytes(json_bytes)
        (self.repo / yaml_manifest).write_bytes(yaml_bytes)
        event = self.push()
        self.publish(self.base, event)
        with contextlib.chdir(self.repo):
            release.refresh_main()
            contents = release.manifest_content("origin/main")
        self.assertEqual(
            contents[manifest].encode(), json_bytes.replace(b'"version" : "0.1.0"', b'"version" : "0.1.1"'),
        )
        self.assertEqual(contents[yaml_manifest].encode(), yaml_bytes.replace(b"0.1.0", b"0.1.1"))
