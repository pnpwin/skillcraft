import errno
import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import learning
from scripts.learning_selection import (
    discover_local_skills,
    linked_root_candidates,
    linked_skill_target,
)


def _skill(directory: Path, *, name: str | None = None, body: str = "private body") -> None:
    directory.mkdir(parents=True)
    title = f"name: {name}\n" if name else ""
    (directory / "SKILL.md").write_text(f"---\n{title}description: Test fixture.\n---\n{body}\n",
                                        encoding="utf-8")


@contextmanager
def _interrupted(path, method="open"):
    """Fail one actual lookup, not the discovery result."""
    owner = os if method == "stat" else Path
    original = getattr(owner, method)
    calls = 0

    def interrupt(current, *args, **kwargs):
        nonlocal calls
        if current == path:
            calls += 1
            if calls == 1:
                raise OSError(errno.EIO, "Temporary read failure")
        return original(current, *args, **kwargs)

    with patch.object(owner, method, interrupt):
        yield
    if not calls:
        raise AssertionError(f"Missing {method} call")


class LearningSelectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_project_discovery_preserves_exact_ids_and_rechecks_new_directories(self) -> None:
        _skill(self.root / ".agents/skills/my_skill", name="my_skill")
        _skill(self.root / ".codex/skills/my_skill", name="my_skill")

        first = discover_local_skills(self.root, scope="project")
        self.assertEqual(first, {
            "my_skill": [".agents/skills/my_skill", ".codex/skills/my_skill"]
        })

        _skill(self.root / "opencode/skills/third")
        self.assertEqual(
            discover_local_skills(self.root, scope="project")["third"],
            ["opencode/skills/third"],
        )

    def test_declared_name_must_match_case_sensitive_folder_name(self) -> None:
        _skill(self.root / ".agents/skills/mismatched-folder", name="Mismatch")
        _skill(self.root / ".agents/skills/Match", name="Match")

        self.assertEqual(discover_local_skills(self.root, scope="project"), {
            "Match": [".agents/skills/Match"]
        })

    def test_home_scope_supports_hermes_categories_and_config_opencode(self) -> None:
        _skill(self.root / ".hermes/skills/research/local-helper", name="local-helper")
        _skill(self.root / ".config/opencode/skills/opencode-helper")
        _skill(self.root / ".agents/skills/agent-helper")

        self.assertEqual(discover_local_skills(self.root, scope="home"), {
            "agent-helper": [".agents/skills/agent-helper"],
            "local-helper": [".hermes/skills/research/local-helper"],
            "opencode-helper": [".config/opencode/skills/opencode-helper"],
        })

    def test_excludes_bundled_and_hub_installed_hermes_skills(self) -> None:
        hermes = self.root / ".hermes/skills"
        _skill(hermes / "research/bundled-skill")
        (hermes / ".bundled_manifest").write_text("bundled-skill:deadbeef\n", encoding="utf-8")
        _skill(hermes / "software-development/marketplace-installed")
        lock = hermes / ".hub/lock.json"
        lock.parent.mkdir()
        lock.write_text(
            '{"version":1,"installed":{"market-skill":{"install_path":'
            '"software-development/marketplace-installed"}}}',
            encoding="utf-8",
        )
        _skill(hermes / "research/user-authored", name="user-authored")

        self.assertEqual(discover_local_skills(self.root, scope="project"), {
            "user-authored": [".hermes/skills/research/user-authored"]
        })

    def test_unreadable_hermes_hub_provenance_fails_closed(self) -> None:
        hermes = self.root / ".hermes/skills"
        _skill(hermes / "research/not-identified")
        lock = hermes / ".hub/lock.json"
        lock.parent.mkdir()
        lock.write_text("{broken", encoding="utf-8")

        self.assertEqual(discover_local_skills(self.root, scope="project"), {})

    def test_excludes_symlink_package_git_and_plugin_roots(self) -> None:
        _skill(self.root / ".codex/skills/.system/hidden")
        _skill(self.root / ".agents/skills/package")
        (self.root / ".agents/skills/package/plugin.json").write_text("{}", encoding="utf-8")
        _skill(self.root / ".agents/skills/git-package")
        (self.root / ".agents/skills/git-package/.git").mkdir()
        _skill(self.root / ".agents/skills/plugins/installed")
        _skill(self.root / ".agents/skills/real")
        (self.root / ".agents/skills/real/package.json").write_text("{}", encoding="utf-8")
        (self.root / ".agents/skills/alias").symlink_to(
            self.root / ".agents/skills/real", target_is_directory=True
        )

        self.assertEqual(discover_local_skills(self.root, scope="project"), {
            "real": [".agents/skills/real"]
        })

    def test_excludes_git_checkout_at_discovery_root_in_both_scopes(self) -> None:
        _skill(self.root / ".agents/skills/managed")
        (self.root / ".agents/skills/.git").mkdir()
        _skill(self.root / ".codex/skills/local")
        (self.root / ".git").mkdir()

        for scope in ("project", "home"):
            with self.subTest(scope=scope):
                self.assertEqual(discover_local_skills(self.root, scope=scope), {
                    "local": [".codex/skills/local"],
                })

    def test_excludes_git_worktree_above_discovery_root_in_both_scopes(self) -> None:
        _skill(self.root / ".agents/skills/managed")
        (self.root / ".agents/.git").write_text("gitdir: /checkout/worktrees/skills\n", encoding="utf-8")
        _skill(self.root / ".codex/skills/local")

        for scope in ("project", "home"):
            with self.subTest(scope=scope):
                self.assertEqual(discover_local_skills(self.root, scope=scope), {
                    "local": [".codex/skills/local"],
                })

    def test_missing_roots_and_unknown_scope_are_empty(self) -> None:
        self.assertEqual(discover_local_skills(self.root, scope="project"), {})
        self.assertEqual(discover_local_skills(self.root, scope="home"), {})
        self.assertEqual(discover_local_skills(self.root, scope="unknown"), {})

    def selected(self, *, scope="project", pin=None, **options):
        raw = {"skills": {"shared": {"source": pin}}} if pin else {}
        return learning.selected_skills(self.root, raw, scope, "all", **options)

    def test_interrupted_manifest_reserves_only_that_id_in_both_scopes(self):
        first = ".agents/skills/shared"
        second = ".hermes/skills/team/shared"
        for path in (first, second, ".codex/skills/another"):
            _skill(self.root / path)

        for scope in ("project", "home"):
            for failed, visible in ((first, second), (second, first)):
                manifest = self.root / failed / "SKILL.md"
                for pin in (None, failed, visible):
                    with self.subTest(scope=scope, failed=failed, pin=pin):
                        with _interrupted(manifest):
                            result = self.selected(scope=scope, pin=pin)
                        self.assertIn("another", result)
                        if pin == visible:
                            self.assertEqual(result["shared"]["source"], pin)
                        else:
                            self.assertNotIn("shared", result)
                self.assertEqual(set(self.selected(scope=scope)), {"another"})

    def test_unlisted_root_or_hermes_category_keeps_only_verified_pins(self):
        visible = ".agents/skills/shared"
        hidden = ".hermes/skills/team/shared"
        for path in (visible, hidden, ".codex/skills/another"):
            _skill(self.root / path)
        category = (self.root / hidden).parent
        for folder in (category.parent, category):
            for pin in (None, visible, hidden):
                with self.subTest(folder=folder, pin=pin):
                    with _interrupted(folder, "iterdir"):
                        result = self.selected(pin=pin)
                    self.assertEqual(set(result), {"shared"} if pin == visible else set())
                    if result:
                        self.assertEqual(result["shared"]["source"], visible)
            self.assertEqual(set(self.selected()), {"another"})
        category.rename(self.root / "retired")
        self.assertEqual(set(self.selected()), {"another", "shared"})
        self.assertNotIn("shared", self.selected(pin=hidden))

    def test_missing_and_managed_roots_do_not_reserve_an_id(self):
        local = self.root / ".agents/skills/shared"
        _skill(local)
        self.assertIn("shared", self.selected())
        hermes = self.root / ".hermes/skills"
        _skill(hermes / "shared")
        manifest = hermes / ".bundled_manifest"
        manifest.write_text("shared:bundled\n")
        self.assertIn("shared", self.selected())
        manifest.unlink()
        (hermes / ".git").mkdir()
        self.assertIn("shared", self.selected())

    def test_known_managed_packages_do_not_need_a_readable_skill_manifest(self):
        _skill(self.root / ".agents/skills/shared")
        _skill(self.root / ".codex/skills/another")
        hermes = self.root / ".hermes/skills"
        _skill(hermes / "shared")
        _skill(hermes / "category/installed")
        (hermes / "shared/.git").mkdir()
        (hermes / ".hub").mkdir()
        (hermes / ".hub/lock.json").write_text('{"installed":{"pkg":{"install_path":"category"}}}')
        original = os.stat
        denied = []

        def interrupt(path, *args, **kwargs):
            if isinstance(path, (str, Path)) and Path(path) in (
                    hermes / "shared/SKILL.md", hermes / "category", hermes / "category/installed/SKILL.md"):
                denied.append(path)
                raise PermissionError("Managed fixture")
            return original(path, *args, **kwargs)

        with patch.object(os, "stat", interrupt):
            self.assertEqual(set(self.selected()), {"shared", "another"})
        self.assertEqual(denied, [])

    def test_category_with_a_dangling_manifest_still_contains_skills(self):
        _skill(self.root / ".agents/skills/shared")
        category = self.root / ".hermes/skills/team"
        _skill(category / "shared")
        _skill(category / "extra")
        (category / "SKILL.md").symlink_to("missing")
        self.assertEqual(set(self.selected()), {"extra"})
        (category / "missing").write_text("---\nname: team\n---\n")
        self.assertEqual(set(self.selected()), {"shared"})

    def test_bundled_leaf_and_linked_install_do_not_require_manifest_access(self):
        hermes = self.root / ".hermes/skills"
        checkout = self.root / "approved"
        for name in ("shared", "top", "install", "local"):
            _skill(self.root / ".agents/skills" / name)
        for directory in (hermes / "group/shared", hermes / "top", checkout / "install"):
            _skill(directory)
        (hermes / ".bundled_manifest").write_text("shared:bundle\ntop:bundle\n")
        (checkout / "plugin.json").write_text("{}")
        (hermes / "install").symlink_to(checkout / "install", target_is_directory=True)
        for directory in (hermes / "group/shared", hermes / "top", checkout.resolve() / "install"):
            original = Path.stat

            def interrupt(path, *args, **kwargs):
                if path == directory / "SKILL.md":
                    raise OSError(errno.EIO, "Cannot stat manifest")
                return original(path, *args, **kwargs)

            with self.subTest(directory=directory), patch.object(Path, "stat", interrupt):
                self.assertEqual(set(self.selected(linked_roots=(checkout.resolve(),))),
                                 {"shared", "top", "install", "local"})

    def test_hermes_category_name_matching_a_bundle_is_not_a_managed_subtree(self):
        _skill(self.root / ".agents/skills/shared")
        hermes = self.root / ".hermes/skills"
        _skill(hermes / "team/shared")
        _skill(hermes / "team/another")
        (hermes / ".bundled_manifest").write_text("team:bundle\n")
        self.assertEqual(set(self.selected()), {"another"})
        with _interrupted(hermes / "team/SKILL.md", "stat"):
            self.assertNotIn("shared", self.selected())

    def test_cyclic_alias_does_not_obscure_a_local_skill(self):
        _skill(self.root / ".agents/skills/shared")
        alias = self.root / ".codex/skills/shared"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(alias.name, target_is_directory=True)
        self.assertIn("shared", self.selected(linked_roots=(self.root.resolve(),)))

    def test_cyclic_category_manifest_does_not_hide_children(self):
        category = self.root / ".hermes/skills/team"
        _skill(category / "child")
        _skill(self.root / ".agents/skills/another")
        (category / "SKILL.md").symlink_to("SKILL.md")
        self.assertEqual(set(self.selected()), {"another", "child"})

    def test_hermes_category_lookup_failure_reserves_only_possible_skills(self):
        hermes = self.root / ".hermes/skills"
        category = hermes / "team"
        _skill(category / "shared")
        _skill(category / "managed")
        (category / "managed/.git").mkdir()
        (category / "LICENSE").write_text("Fixture")
        for name in ("shared", "team", "other", "LICENSE", "managed"):
            _skill(self.root / ".agents/skills" / name)
        for bundled in (False, True):
            if bundled:
                (hermes / ".bundled_manifest").write_text("team:bundle\n")
            for marker in ("plugin.json", "SKILL.md"):
                with self.subTest(bundled=bundled, marker=marker), _interrupted(category / marker, "stat"):
                    result = self.selected()
                self.assertNotIn("shared", result)
                self.assertTrue({"other", "LICENSE", "managed"} <= result.keys())
                if bundled:
                    self.assertIn("team", result)

    def test_approved_link_does_not_depend_on_root_order_during_a_lookup_failure(self):
        outer = (self.root / "approved").resolve()
        inner = outer / "team"
        _skill(inner / "shared")
        alias = self.root / ".codex/skills/shared"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(inner / "shared", target_is_directory=True)
        original = Path.stat

        def interrupt(path, *args, **kwargs):
            if path == inner / ".git":
                raise OSError(errno.EIO, "Cannot check outer root")
            return original(path, *args, **kwargs)

        with patch.object(Path, "stat", interrupt):
            for roots in ((outer, inner), (inner, outer), (inner,), (outer,)):
                with self.subTest(roots=roots):
                    result = self.selected(pin=".codex/skills/shared", linked_roots=roots)
                    self.assertEqual("shared" in result, inner in roots)

    def test_confirmed_hub_alias_remains_managed_despite_unavailable_inner_provenance(self):
        outer = (self.root / "approved").resolve()
        inner = outer / "team"
        _skill(inner / "shared")
        _skill(self.root / ".agents/skills/shared")
        alias = self.root / ".codex/skills/shared"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(inner / "shared", target_is_directory=True)
        for path in (inner, outer):
            (path / ".hub").mkdir()
        (inner / ".hub/lock.json").write_text("{invalid")
        self.assertNotIn("shared", self.selected(linked_roots=(outer,)))
        (outer / ".hub/lock.json").write_text('{"installed":{"pkg":{"install_path":"team/shared"}}}')
        self.assertIn("shared", self.selected(linked_roots=(outer,)))

    def test_managed_marker_wins_over_independent_lookup_failure(self):
        hermes = self.root / ".hermes/skills"
        category = hermes / "team"
        _skill(category / "shared")
        _skill(self.root / ".agents/skills/shared")
        _skill(self.root / ".agents/skills/another")
        for directory in (category, hermes):
            marker = directory / ".codex-plugin/plugin.json"
            marker.parent.mkdir()
            marker.write_text("{}")
            for early in ("plugin.json", ".git"):
                with self.subTest(directory=directory, early=early), _interrupted(directory / early, "stat"):
                    result = self.selected()
                    self.assertEqual(set(result), {"shared", "another"})
            marker.unlink()

    def test_cyclic_package_marker_does_not_hide_a_local_or_managed_source(self):
        source = self.root / ".agents/skills/shared"
        _skill(source)
        (source / "plugin.json").symlink_to("plugin.json")
        self.assertIn("shared", self.selected())
        (source / "marketplace.json").write_text("{}")
        _skill(self.root / ".codex/skills/shared")
        self.assertEqual(self.selected()["shared"]["source"], ".codex/skills/shared")

    def test_mismatched_alias_name_is_rejected_before_target_provenance(self):
        _skill(self.root / ".agents/skills/shared")
        target = (self.root / "approved/other").resolve()
        _skill(target)
        alias = self.root / ".codex/skills/shared"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(target, target_is_directory=True)
        original = Path.stat

        def interrupt(path, *args, **kwargs):
            if path == target / ".git":
                raise OSError(errno.EIO, "An unrelated checkout")
            return original(path, *args, **kwargs)

        with patch.object(Path, "stat", interrupt):
            self.assertIn("shared", self.selected(linked_roots=(target.parent,)))

    def test_missing_or_managed_root_wins_over_unknown_ancestor_marker(self):
        hermes = self.root / ".hermes"
        hermes.mkdir()
        _skill(self.root / ".agents/skills/shared")
        _skill(self.root / ".codex/skills/another")
        for state in ("missing", "managed", "unverified"):
            if state == "managed":
                _skill(hermes / "skills/shared")
                (hermes / "skills/.git").mkdir()
            if state == "unverified":
                (hermes / "skills/.git").rmdir()
            with self.subTest(state=state), _interrupted(hermes / "plugin.json", "stat"):
                self.assertEqual(set(self.selected()), set() if state == "unverified" else {"shared", "another"})

    def test_unreachable_manifest_link_only_affects_possible_children(self):
        for name in ("shared", "team", "another"):
            _skill(self.root / ".agents/skills" / name)
        category = self.root / ".hermes/skills/team"
        _skill(category / "shared")
        manifest = category / "SKILL.md"
        manifest.symlink_to("missing")
        original = Path.stat

        def interrupt(path, *args, **kwargs):
            if path == manifest and kwargs.get("follow_symlinks", True):
                raise PermissionError("Unreadable destination")
            return original(path, *args, **kwargs)

        with patch.object(Path, "stat", interrupt):
            self.assertEqual(set(self.selected()), {"team", "another"})

    def test_inconsistent_ancestor_lookup_cannot_hide_a_checkout(self):
        hermes = self.root / ".hermes"
        _skill(hermes / "skills/shared")
        (hermes / ".git").mkdir()
        for code in (errno.ENOENT, errno.ENOTDIR):
            original = os.stat
            failures = []

            def interrupt(path, *args, **kwargs):
                if path == hermes and not failures:
                    failures.append(path)
                    raise OSError(code, "Ancestor disappeared")
                return original(path, *args, **kwargs)

            with self.subTest(code=code), patch.object(os, "stat", interrupt), patch.object(os, "lstat", interrupt):
                self.assertEqual(self.selected(), {})
                self.assertEqual(failures, [hermes])

    def test_known_managed_alias_wins_over_uncertain_checkout_inside_approved_root(self):
        _skill(self.root / ".agents/skills/shared")
        checkout = (self.root / "approved").resolve()
        target = checkout / "shared"
        _skill(target)
        alias = self.root / ".codex/skills/shared"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(target, target_is_directory=True)
        roots = (checkout,)
        original = Path.stat

        def interrupt(path, *args, **kwargs):
            if path == target / ".git":
                raise OSError(errno.EIO, "Checkout status unknown")
            if path == target / "SKILL.md":
                self.fail("An incomplete checkout check cannot grant access")
            return original(path, *args, **kwargs)

        with patch.object(Path, "stat", interrupt):
            self.assertNotIn("shared", self.selected(linked_roots=roots))
            self.assertNotIn("shared", self.selected(pin=".codex/skills/shared", linked_roots=roots))
            (checkout / "plugin.json").write_text("{}")
            self.assertIn("shared", self.selected(linked_roots=roots))
            self.assertNotIn("shared", self.selected(pin=".codex/skills/shared", linked_roots=roots))

    def test_confirmed_bundle_is_excluded_despite_unavailable_hub_metadata(self):
        _skill(self.root / ".agents/skills/shared")
        hermes = self.root / ".hermes/skills"
        _skill(hermes / "shared")
        (hermes / ".bundled_manifest").write_text("shared:bundled\n")
        lock = hermes / ".hub/lock.json"
        lock.parent.mkdir()
        lock.write_text('{"installed":{}}')
        with _interrupted(lock):
            self.assertIn("shared", self.selected())

    def test_unapproved_alias_and_symlinked_manifest_do_not_hide_local_source(self):
        local = self.root / ".agents/skills/shared"
        _skill(local)
        outside = self.root / "outside"
        _skill(outside / "shared")
        (outside / ".hub").mkdir()
        (outside / ".hub/lock.json").write_text("{invalid")
        alias = self.root / ".codex/skills/shared"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(outside / "shared", target_is_directory=True)
        self.assertIn("shared", self.selected(linked_roots=(local.parent.resolve(),)))
        alias.unlink()
        alias.mkdir()
        manifest = alias / "SKILL.md"
        manifest.symlink_to(outside / "shared/SKILL.md")
        original = os.stat

        def reject_follow(path, *args, **kwargs):
            if path == manifest and kwargs.get("follow_symlinks", True):
                raise PermissionError("Unreadable destination")
            return original(path, *args, **kwargs)

        with patch.object(os, "stat", reject_follow):
            self.assertIn("shared", self.selected())

    def test_unavailable_provenance_is_not_proof_of_a_managed_install(self):
        _skill(self.root / ".agents/skills/shared")
        _skill(self.root / ".codex/skills/another")
        hermes = self.root / "profiles/work/skills"
        _skill(hermes / "shared")
        lock = hermes / ".hub/lock.json"
        lock.parent.mkdir()
        lock.write_text('{"installed":{}}')
        manifest = hermes / ".bundled_manifest"
        manifest.write_text("")
        for marker in (manifest, lock):
            with self.subTest(marker=marker):
                with _interrupted(marker):
                    self.assertEqual(set(self.selected(scope="home", hermes_home=hermes.parent)), {"another"})
        self.assertIn("shared", self.selected(scope="home"))

    def test_unreadable_authorized_link_cannot_resolve_a_local_duplicate(self):
        source = self.root / "approved"
        _skill(source / "shared")
        local = ".agents/skills/shared"
        _skill(self.root / local)
        alias = self.root / ".codex/skills/shared"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(source / "shared", target_is_directory=True)
        roots = (source.resolve(),)
        self.assertIn("shared", self.selected())
        self.assertFalse(self.selected(linked_roots=roots))
        with _interrupted(source.resolve() / "shared/SKILL.md"):
            self.assertFalse(self.selected(linked_roots=roots))
        self.assertEqual(self.selected(pin=local, linked_roots=roots)["shared"]["source"], local)
        settings = self.selected(pin=".codex/skills/shared", linked_roots=roots)["shared"]
        self.assertEqual(settings["linked_target"], str(source.resolve() / "shared"))
        self.assertIs(settings["auto_apply"], False)

    def test_retarget_between_link_lookups_invalidates_the_selection(self):
        first = self.root / "approved/one/shared"
        second = self.root / "approved/two/shared"
        for path in (first, second):
            _skill(path)
        alias = self.root / ".agents/skills/shared"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(first, target_is_directory=True)
        roots = (first.parent.parent.resolve(),)
        original = Path.read_text

        def move(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            if path == first.resolve() / "SKILL.md":
                alias.unlink()
                alias.symlink_to(second, target_is_directory=True)
            return result

        with patch.object(Path, "read_text", move):
            self.assertFalse(self.selected(linked_roots=roots))
        self.assertEqual(self.selected(linked_roots=roots)["shared"]["linked_target"], str(second.resolve()))

    def test_linked_skill_is_admitted_only_from_explicit_source_root(self) -> None:
        approved = self.root / "checkout/skills"
        _skill(approved / "linked-helper", name="linked-helper")
        sibling = self.root / "checkout-other/skills"
        _skill(sibling / "sibling-helper", name="sibling-helper")
        aliases = self.root / ".agents/skills"
        aliases.mkdir(parents=True)
        (aliases / "linked-helper").symlink_to(approved / "linked-helper", target_is_directory=True)
        (aliases / "sibling-helper").symlink_to(sibling / "sibling-helper", target_is_directory=True)

        self.assertEqual(discover_local_skills(self.root, scope="project"), {})
        self.assertEqual(discover_local_skills(
            self.root, scope="project", linked_skill_roots=(approved.resolve(),)
        ), {"linked-helper": [".agents/skills/linked-helper"]})
        self.assertEqual(linked_skill_target(aliases / "linked-helper", (approved.resolve(),)),
                         (approved / "linked-helper").resolve())
        self.assertIsNone(linked_skill_target(aliases / "sibling-helper", (approved.resolve(),)))

    def test_linked_target_must_be_strictly_inside_root_and_alias_id_must_match(self) -> None:
        approved = self.root / "sources"
        _skill(approved / "canonical", name="canonical")
        _skill(approved / "other", name="other")
        aliases = self.root / ".codex/skills"
        aliases.mkdir(parents=True)
        (aliases / "renamed").symlink_to(approved / "canonical", target_is_directory=True)
        (aliases / "canonical").symlink_to(approved, target_is_directory=True)

        self.assertIsNone(linked_skill_target(aliases / "renamed", (approved.resolve(),)))
        self.assertIsNone(linked_skill_target(aliases / "canonical", (approved.resolve(),)))

    def test_linked_target_rejects_broken_escaped_and_retargeted_links(self) -> None:
        approved = self.root / "approved"
        outside = self.root / "outside"
        _skill(approved / "helper", name="helper")
        _skill(outside / "helper", name="helper")
        aliases = self.root / ".agents/skills"
        aliases.mkdir(parents=True)
        broken = aliases / "helper"
        broken.symlink_to(approved / "missing", target_is_directory=True)
        self.assertIsNone(linked_skill_target(broken, (approved.resolve(),)))
        broken.unlink()
        broken.symlink_to(outside / "helper", target_is_directory=True)
        self.assertIsNone(linked_skill_target(broken, (approved.resolve(),)))
        broken.unlink()
        broken.symlink_to(approved / "helper", target_is_directory=True)
        self.assertEqual(linked_skill_target(broken, (approved.resolve(),)), (approved / "helper").resolve())
        broken.unlink()
        broken.symlink_to(outside / "helper", target_is_directory=True)
        self.assertIsNone(linked_skill_target(broken, (approved.resolve(),)))

    def test_linked_target_rejects_canonical_managed_ancestry_and_nested_repo(self) -> None:
        managed_root = self.root / "plugins" / "approved"
        _skill(managed_root / "managed", name="managed")
        nested_root = self.root / "approved-nested"
        _skill(nested_root / "repo-skill", name="repo-skill")
        (nested_root / "repo-skill/.git").mkdir()
        aliases = self.root / ".agents/skills"
        aliases.mkdir(parents=True)
        (aliases / "managed").symlink_to(managed_root / "managed", target_is_directory=True)
        (aliases / "repo-skill").symlink_to(nested_root / "repo-skill", target_is_directory=True)

        self.assertIsNone(linked_skill_target(aliases / "managed", (managed_root.resolve(),)))
        self.assertIsNone(linked_skill_target(aliases / "repo-skill", (nested_root.resolve(),)))

    def test_linked_target_rechecks_plugin_and_hermes_metadata(self) -> None:
        approved = self.root / "sources"
        plugin = approved / "plugin-source" / "helper"
        _skill(plugin, name="helper")
        (plugin.parent / "plugin.json").write_text("{}", encoding="utf-8")
        bundled_root = self.root / ".hermes/skills"
        bundled = bundled_root / "research/bundled"
        _skill(bundled, name="bundled")
        (bundled_root / ".bundled_manifest").write_text("bundled:deadbeef\n", encoding="utf-8")
        hub_root = bundled_root
        hub = hub_root / "research/hub-managed"
        _skill(hub, name="hub-managed")
        lock = hub_root / ".hub/lock.json"
        lock.parent.mkdir(parents=True)
        lock.write_text('{"installed":{"pkg":{"install_path":"research/hub-managed"}}}',
                        encoding="utf-8")
        aliases = self.root / ".agents/skills"
        aliases.mkdir(parents=True)
        for name, target in (("helper", plugin), ("bundled", bundled), ("hub-managed", hub)):
            (aliases / name).symlink_to(target, target_is_directory=True)

        self.assertIsNone(linked_skill_target(aliases / "helper", (approved.resolve(),)))
        self.assertIsNone(linked_skill_target(aliases / "bundled", (self.root.resolve(),)))
        self.assertIsNone(linked_skill_target(aliases / "hub-managed", (self.root.resolve(),)))

    def test_hermes_alias_categories_are_supported_without_following_symlinked_parent(self) -> None:
        approved = self.root / "source"
        _skill(approved / "category-helper", name="category-helper")
        aliases = self.root / ".hermes/skills/research"
        aliases.mkdir(parents=True)
        (aliases / "category-helper").symlink_to(approved / "category-helper", target_is_directory=True)
        parent_target = self.root / "outside-category"
        _skill(parent_target / "escaped", name="escaped")
        (self.root / ".hermes/skills/linked-category").symlink_to(parent_target, target_is_directory=True)

        self.assertEqual(discover_local_skills(
            self.root, scope="home", linked_skill_roots=(approved.resolve(),)
        ), {"category-helper": [".hermes/skills/research/category-helper"]})

    def test_linked_allowlist_root_inside_user_checkout_is_allowed(self) -> None:
        checkout = self.root / "checkout"
        (checkout / ".git").mkdir(parents=True)
        approved = checkout / "skill-sources"
        _skill(approved / "checkout-helper", name="checkout-helper")
        aliases = self.root / ".agents/skills"
        aliases.mkdir(parents=True)
        (aliases / "checkout-helper").symlink_to(approved / "checkout-helper", target_is_directory=True)

        self.assertEqual(discover_local_skills(
            self.root, scope="project", linked_skill_roots=(approved.resolve(),)
        ), {"checkout-helper": [".agents/skills/checkout-helper"]})

    def test_linked_target_rejects_replaced_allowlist_root_and_does_not_read_unapproved_skill(self) -> None:
        real_root = self.root / "real-source"
        _skill(real_root / "helper", name="helper")
        approved_link = self.root / "approved-source"
        approved_link.symlink_to(real_root, target_is_directory=True)
        approved = self.root / "approved"
        approved.mkdir()
        aliases = self.root / ".agents/skills"
        aliases.mkdir(parents=True)
        (aliases / "helper").symlink_to(real_root / "helper", target_is_directory=True)

        self.assertIsNone(linked_skill_target(aliases / "helper", (approved_link,)))
        with patch("scripts.learning_selection._skill_id", side_effect=AssertionError("read target")) as read_skill:
            self.assertIsNone(linked_skill_target(aliases / "helper", (approved.resolve(),)))
        read_skill.assert_not_called()

    def test_custom_hermes_profile_metadata_is_checked_on_canonical_ancestors(self) -> None:
        hermes_root = self.root / "custom-hermes/profiles/work/skills"
        _skill(hermes_root / "custom-managed", name="custom-managed")
        lock = hermes_root / ".hub/lock.json"
        lock.parent.mkdir(parents=True)
        lock.write_text(
            '{"installed":{"package":{"install_path":"custom-managed"}}}',
            encoding="utf-8",
        )
        aliases = self.root / ".agents/skills"
        aliases.mkdir(parents=True)
        (aliases / "custom-managed").symlink_to(
            hermes_root / "custom-managed", target_is_directory=True
        )

        self.assertIsNone(linked_skill_target(
            aliases / "custom-managed", (self.root.resolve(),)
        ))

    def test_linked_root_candidates_group_safe_aliases_without_reading_skill_content(self) -> None:
        sources = self.root / "sources"
        _skill(sources / "alpha", name="alpha")
        _skill(sources / "beta", name="beta")
        aliases = self.root / ".agents/skills"
        aliases.mkdir(parents=True)
        (aliases / "alpha").symlink_to(sources / "alpha", target_is_directory=True)
        (aliases / "beta").symlink_to(sources / "beta", target_is_directory=True)

        with patch("scripts.learning_selection._skill_id", side_effect=AssertionError("read target")) as read_skill:
            candidates = linked_root_candidates(self.root, scope="project")
        read_skill.assert_not_called()
        self.assertEqual(candidates, {
            sources.resolve(): (
                (".agents/skills/alpha", (sources / "alpha").resolve()),
                (".agents/skills/beta", (sources / "beta").resolve()),
            ),
        })

    def test_linked_root_candidates_honor_exclusions_pins_and_existing_roots(self) -> None:
        sources = self.root / "sources"
        for name in ("alpha", "beta", "gamma"):
            _skill(sources / name, name=name)
        aliases = self.root / ".agents/skills"
        aliases.mkdir(parents=True)
        for name in ("alpha", "beta", "gamma"):
            (aliases / name).symlink_to(sources / name, target_is_directory=True)

        candidates = linked_root_candidates(
            self.root,
            scope="project",
            exclude=("alpha",),
            pins={"beta": ".agents/skills/beta"},
        )
        self.assertEqual(candidates, {
            sources.resolve(): (
                (".agents/skills/beta", (sources / "beta").resolve()),
                (".agents/skills/gamma", (sources / "gamma").resolve()),
            ),
        })
        self.assertEqual(linked_root_candidates(
            self.root,
            scope="project",
            linked_skill_roots=(sources.resolve(),),
        ), {})

    def test_linked_root_candidates_reject_source_root_checkout(self) -> None:
        checkout_sources = self.root / "checkout-sources"
        _skill(checkout_sources / "nested", name="nested")
        (checkout_sources / ".git").mkdir()
        root_aliases = self.root / ".agents/skills"
        root_aliases.mkdir(parents=True)
        (root_aliases / "nested").symlink_to(checkout_sources / "nested", target_is_directory=True)

        self.assertEqual(linked_root_candidates(self.root, scope="project"), {})

    def test_preview_accepts_external_checkout_but_skips_checkout_nested_inside_it(self) -> None:
        project = self.root / "project"
        aliases = project / ".agents/skills"
        aliases.mkdir(parents=True)
        checkout = (self.root / "external").resolve()
        (checkout / ".git").mkdir(parents=True)
        _skill(checkout / "plain", name="plain")
        nested = checkout / "nested"
        (nested / ".git").mkdir(parents=True)
        _skill(nested / "skills/helper", name="helper")
        (aliases / "plain").symlink_to(checkout / "plain", target_is_directory=True)
        (aliases / "helper").symlink_to(nested / "skills/helper", target_is_directory=True)
        self.assertEqual(linked_root_candidates(project, scope="project"), {
            checkout: ((".agents/skills/plain", checkout / "plain"),),
        })

    def test_explicit_git_root_remains_valid_but_preview_rejects_nested_repo_boundaries(self) -> None:
        explicit_root = self.root / "explicit-repo"
        (explicit_root / ".git").mkdir(parents=True)
        _skill(explicit_root / "explicit-helper", name="explicit-helper")
        aliases = self.root / ".agents/skills"
        aliases.mkdir(parents=True)
        explicit_link = aliases / "explicit-helper"
        explicit_link.symlink_to(explicit_root / "explicit-helper", target_is_directory=True)
        self.assertEqual(
            linked_skill_target(explicit_link, (explicit_root.resolve(),)),
            (explicit_root / "explicit-helper").resolve(),
        )
        self.assertEqual(linked_root_candidates(self.root, scope="project"), {})

        explicit_link.unlink()
        nested_root = self.root / "sources"
        _skill(nested_root / "nested-helper", name="nested-helper")
        (nested_root / "nested-helper/.git").mkdir()
        nested_link = aliases / "nested-helper"
        nested_link.symlink_to(nested_root / "nested-helper", target_is_directory=True)
        self.assertEqual(linked_root_candidates(self.root, scope="project"), {})
        self.assertEqual(linked_root_candidates(
            self.root,
            scope="project",
            linked_skill_roots=(nested_root.resolve(),),
        ), {})
