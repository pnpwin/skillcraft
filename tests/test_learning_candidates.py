import tempfile
from contextlib import contextmanager
import hashlib
import json
import os
from types import ModuleType
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import learning_candidates
from scripts.learning_metadata import stamp_skill, timestamp_text
from scripts.learning_revision_review import review_revision, verify_receipt
from scripts.utils import frontmatter, parse_frontmatter
from tests import isolated_home
from tests.revision_review_fixtures import approve


class LearningCandidates(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_home())

    def test_skillcraft_metadata_is_in_the_published_snapshot_and_restored_on_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / 'project'
            project.mkdir()
            state = root / 'state'
            source_text = ('---\nname: demo\ndescription: Example\nmetadata: # author metadata\n'
                           '  owner: example # keep this\n---\n\n# Original\n')
            proposal = self.tree(root / 'proposal', source_text)
            args = {'project_root': project, 'state_dir': state}
            with patch.object(learning_candidates.time, 'time', return_value=1000):
                created = learning_candidates.stage_candidate(content_path=proposal, name='demo', **args)
            installed, _ = learning_candidates.load_candidate(candidate_id=created['id'], state_dir=state)
            self.assertEqual(installed['candidate_hash'], created['candidate_hash'])
            learning_candidates.apply_candidate(candidate_id=created['id'], manual=True, **args)
            target = Path(created['target_path'])
            file = target / 'SKILL.md'
            prior = file.read_text(encoding='utf-8')
            meta, _ = frontmatter(file)
            self.assertEqual(meta['metadata'], {'owner': 'example', 'provenance': 'skillcraft',
                                                'created_at': timestamp_text(1000)})
            self.assertIn('owner: example # keep this', prior)
            self.assertIn(f'created_at: "{timestamp_text(1000)}"', prior)
            self.assertEqual(proposal.joinpath('SKILL.md').read_text(encoding='utf-8'), source_text)

            revision = self.tree(root / 'revision', prior.replace('# Original', '# Revised'))
            with patch.object(learning_candidates.time, 'time', return_value=2000):
                staged = learning_candidates.stage_candidate(content_path=revision, name='demo', kind='revision',
                                                             source_path=target, **args)
            self.assertEqual(file.read_text(encoding='utf-8'), prior)
            learning_candidates.apply_candidate(candidate_id=staged['id'], manual=True, **args)
            meta, _ = frontmatter(file)
            self.assertEqual(meta['metadata']['updated_at'], timestamp_text(2000))
            self.assertEqual(meta['metadata']['created_at'], timestamp_text(1000))
            learning_candidates.rollback_candidate(candidate_id=staged['id'], state_dir=state)
            self.assertEqual(file.read_text(encoding='utf-8'), prior)

    def test_metadata_leaves_foreign_skills_and_noop_revisions_unchanged(self):
        foreign = '---\nname: demo\ndescription: Example\nmetadata: {provenance: other}\n---\n# Before\n'
        updated = foreign.replace('# Before', '# After')
        self.assertEqual(stamp_skill(foreign, 1000), foreign)
        self.assertEqual(stamp_skill(updated, 2000, original=foreign), updated)
        owned = foreign.replace('provenance: other', 'owner: example').replace('\n', '\r\n')
        created = stamp_skill(owned, 1000)
        self.assertIn('metadata: {provenance: skillcraft, created_at: "', created)
        self.assertEqual(stamp_skill(created, 2000, original=created), created)
        updated = stamp_skill(created.replace('# Before', '# After'), 2000, original=created)
        repeated = stamp_skill(updated.replace('# After', '# Later'), 3000, original=updated)
        self.assertIn(f'updated_at: "{timestamp_text(3000)}"', repeated)
        self.assertEqual(repeated.count('updated_at:'), 1)
        self.assertNotIn('\n', repeated.replace('\r\n', ''))

    def test_metadata_precedes_an_explicit_yaml_document_end(self):
        text = '---\r\nname: demo\r\ndescription: Check\r\n... # End\r\n---\r\n# Body\r\n'
        stamped = stamp_skill(text, 1000)
        metadata, body = parse_frontmatter(stamped, required=True)
        self.assertEqual(metadata['metadata'], {'provenance': 'skillcraft', 'created_at': timestamp_text(1000)})
        self.assertIn('\r\n... # End\r\n---\r\n', stamped)
        self.assertEqual(body, '# Body\r\n')

    def test_worker_replacements_leave_the_service_stamp_out_of_the_author_diff(self):
        from scripts.learning_metadata import prepare_revision_stamp
        from scripts.learning_worker import apply_replacements

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original_text = ('---\nname: demo\ndescription: Example\nmetadata: {provenance: skillcraft}\n'
                             '---\n# Original\n\n[Guide](references/guide.md)\n')
            source = self.tree(root / 'source' / 'demo', original_text)
            reference = source / 'references' / 'guide.md'
            reference.parent.mkdir()
            reference.write_text('# Old guidance\n', encoding='utf-8')
            changes = [
                ('SKILL.md', original_text.replace('Original', 'Revised')),
                ('references/guide.md', '# New guidance\n'),
                ('assets/example.txt', 'New asset\n'),
            ]
            for label, edits in [(path, [(path, replacement)]) for path, replacement in changes] + [('mixed', changes)]:
                with self.subTest(label=label):
                    target = root / label.replace('/', '-') / 'demo'
                    target.parent.mkdir()
                    proposal = {'changes': [{'path': path, 'content': replacement} for path, replacement in edits]}
                    patch_text = apply_replacements(source, target, proposal, [path for path, _ in edits])
                    self.assertTrue(patch_text)
                    self.assertNotIn('updated_at:', patch_text)
                    self.assertIsNotNone(prepare_revision_stamp(source, target, 2000))
                    meta, _ = frontmatter(target / 'SKILL.md')
                    self.assertEqual(meta['metadata']['updated_at'], timestamp_text(2000))

    def test_manual_resource_revision_preserves_prepared_stamp_across_apply_retry_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = ('---\r\nname: demo\r\ndescription: Example\r\nmetadata: # Keep this comment\r\n'
                        '  provenance: skillcraft\r\n  updated_at: "1970-01-01T00:16:40Z"\r\n---\r\n# Original\r\n')
            source = self.tree(root / 'project/.agents/skills/demo', original)
            (source / 'SKILL.md').chmod(0o640)
            resource = Path('assets/example.txt')
            (source / resource).parent.mkdir()
            (source / resource).write_bytes(b'old\n')
            proposal = root / 'proposal'
            (proposal / resource).parent.mkdir(parents=True)
            (proposal / resource).write_bytes(b'new\n')
            args = {'project_root': root / 'project', 'state_dir': root / 'state'}
            with patch.object(learning_candidates.time, 'time', return_value=2000):
                staged = learning_candidates.stage_candidate(content_path=proposal, name='demo', kind='revision',
                                                             source_path=source, **args)
            prepared = original.replace(timestamp_text(1000), timestamp_text(2000)).encode()
            self.assertEqual((Path(staged['candidate_path']) / 'SKILL.md').read_bytes(), prepared)

            (source / 'SKILL.md').chmod(0o600)
            with self.assertRaisesRegex(ValueError, 'candidate_source_mode_mismatch'):
                learning_candidates.apply_candidate(candidate_id=staged['id'], manual=True, **args)
            (source / 'SKILL.md').chmod(0o640)

            with patch.object(learning_candidates.time, 'time', return_value=3000):
                for _ in range(2):
                    applied = learning_candidates.apply_candidate(candidate_id=staged['id'], manual=True, **args)
                    self.assertEqual(applied['publication']['after_hash'], staged['candidate_hash'])
                    self.assertEqual((source / 'SKILL.md').read_bytes(), prepared)
                    self.assertEqual((source / 'SKILL.md').stat().st_mode & 0o777, 0o640)
                    self.assertEqual((source / resource).read_bytes(), b'new\n')
            learning_candidates.rollback_candidate(candidate_id=staged['id'], state_dir=args['state_dir'])
            self.assertEqual((source / 'SKILL.md').read_bytes(), original.encode())
            self.assertEqual((source / resource).read_bytes(), b'old\n')

    def test_unwritten_legacy_resource_candidate_requires_restage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = self.tree(
                root / 'project/.agents/skills/demo',
                '---\nname: demo\ndescription: Example\nmetadata: {provenance: skillcraft}\n---\n# Original\n',
            )
            proposal = root / 'proposal'
            proposal.mkdir()
            (proposal / 'example.txt').write_text('new\n', encoding='utf-8')
            args = {'project_root': root / 'project', 'state_dir': root / 'state'}
            with patch('scripts.learning_metadata.prepare_revision_stamp', return_value=None):
                legacy = learning_candidates.stage_candidate(content_path=proposal, name='demo', kind='revision',
                                                              source_path=source, **args)

            with self.assertRaisesRegex(ValueError, 'candidate_restage_required'):
                learning_candidates.apply_candidate(candidate_id=legacy['id'], manual=True, **args)
            self.assertFalse((source / 'example.txt').exists())

    def test_opencode_runner_is_available_from_installed_plugin_dependencies(self):
        from scripts.runtime import opencode_runner_executable

        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            runner = package / 'skills/skillcraft/scripts/opencode-runner'
            runner.mkdir(parents=True)
            executable = package / 'node_modules/.bin/tsx'
            executable.parent.mkdir(parents=True)
            executable.write_text('fixture')
            self.assertEqual(opencode_runner_executable(runner), executable)
            installed = package / 'isolated/node_modules/opencode-skillcraft'
            installed_runner = installed / 'skills/skillcraft/scripts/opencode-runner'
            installed_runner.mkdir(parents=True)
            hoisted = installed.parent / '.bin/tsx'
            hoisted.parent.mkdir()
            hoisted.write_text('fixture')
            self.assertEqual(opencode_runner_executable(installed_runner), hoisted)

    def tree(self, path, text):
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(text, encoding="utf-8")
        return path

    def quality_report(self, skill, workspace, previous=None, *, controlled=True,
                       checks=None, include_baseline=True):
        baseline = "previous_skill" if previous else "without_skill"
        candidate_hash = learning_candidates._evaluation_hash(skill)
        baseline_hash = learning_candidates._evaluation_hash(previous) if previous else None
        checks = checks or [("required check", False, True, "deterministic")]
        arms = [(baseline, [(name, before, source) for name, before, _, source in checks]),
                ("with_skill", [(name, after, source) for name, _, after, source in checks])]
        if not include_baseline:
            arms = arms[1:]
        for arm, arm_checks in arms:
            run = workspace / "eval-case-a" / arm / "run-001"
            run.mkdir(parents=True)
            grade = {"evaluation_complete": True, "expectations": [
                {"text": name, "passed": passed, "source": source}
                for name, passed, source in arm_checks]}
            grade_bytes = json.dumps(grade, sort_keys=True).encode()
            (run / "grading.json").write_bytes(grade_bytes)
            rubric = {"expectations": ["required check"]}
            (run / "rubric.json").write_text(json.dumps(rubric))
            rubric_value = {key: rubric.get(key) for key in
                            ["expectations", "assertions", "checks", "expected_output", "required_evidence"]}
            rubric_hash = hashlib.sha256(json.dumps(
                rubric_value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
            (run / "grading-manifest.json").write_text(json.dumps({
                "status": "completed", "result_sha256": hashlib.sha256(grade_bytes).hexdigest(),
                "rubric_hash": rubric_hash}))
        configs = {"without_skill": {"snapshot_hash": None}, "with_skill": {"snapshot_hash": candidate_hash}}
        if previous:
            configs["previous_skill"] = {"snapshot_hash": baseline_hash}
        report = {"errors": 0, "validation_errors": [],
                  "metadata": {"controlled_requested": controlled, "environment_consistent": True,
                               "candidate_hash": candidate_hash, "repeats": 1,
                               "evals": [{"id": "case-a"}], "configurations": configs},
                  "runs": [{"configuration": arm, "included": True, "status": "completed",
                            "quality_complete": True} for arm in (baseline, "with_skill") if
                           include_baseline or arm == "with_skill"]}
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "benchmark.json").write_text(json.dumps(report, sort_keys=True))
        return report

    def render_review(self, workspace):
        output = workspace / "review.html"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("<html>synthetic review</html>")
        return output

    def stage(self, root, kind="new", source=None, collision_roots=()):
        content = self.tree(root / "proposal", "candidate\n")
        (root / "project").mkdir(exist_ok=True)
        return learning_candidates.stage_candidate(
            content_path=content, state_dir=root / "state", project_root=root / "project",
            name="demo", kind=kind, source_path=source, candidate_id="candidate-1",
            collision_roots=collision_roots)

    def test_manual_new_apply_and_hash_checked_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.stage(root)
            with self.assertRaisesRegex(ValueError, "candidate_verification_required"):
                learning_candidates.apply_candidate(candidate_id=record["id"], state_dir=root / "state",
                                                    project_root=root / "project")
            applied = learning_candidates.apply_candidate(candidate_id=record["id"], state_dir=root / "state",
                                                           project_root=root / "project", manual=True)
            target = Path(applied["target_path"])
            self.assertTrue(target.is_dir())
            self.assertEqual(learning_candidates._hash(target), record["candidate_hash"])
            learning_candidates.rollback_candidate(candidate_id=record["id"], state_dir=root / "state")
            self.assertFalse(target.exists())

    def test_executable_new_and_revision_need_explicit_apply_and_isolated_tests(self):
        for kind in ("new", "revision"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                project, state = root / "project", root / "state"
                target = project / ".agents" / "skills" / "demo"
                source = self.tree(target, "before\n") if kind == "revision" else None
                before = learning_candidates._hash(source) if source else None
                project.mkdir(exist_ok=True)
                content = self.tree(root / "proposal", "candidate\n")
                (content / "scripts").mkdir()
                (content / "scripts" / "output.py").write_text("print(42)\n")
                record = learning_candidates.stage_candidate(
                    content_path=content, state_dir=state, project_root=project,
                    name="demo", kind=kind, source_path=source,
                )
                apply = dict(candidate_id=record["id"], state_dir=state, project_root=project)
                command = [["python3", "{candidate}/scripts/output.py"]]
                with patch("scripts.learning_promotion._run_isolated_tests") as gate:
                    with self.assertRaisesRegex(ValueError, "manual_apply_required"):
                        learning_candidates.apply_candidate(
                            **apply, harness="codex", basic_review=lambda *_: {},
                            catalog_probe=lambda *_: None, allowed_tests=command,
                        )
                    with self.assertRaisesRegex(ValueError, "verification_required"):
                        learning_candidates.apply_candidate(**apply, manual=True)
                    gate.assert_not_called()
                    gate.side_effect = RuntimeError("verification_unavailable")
                    with self.assertRaisesRegex(RuntimeError, "verification_unavailable"):
                        learning_candidates.apply_candidate(**apply, manual=True, allowed_tests=command)
                    self.assertEqual(learning_candidates._hash(target) if target.exists() else None, before)

                    def check_copy(staged, frozen, commands):
                        self.assertEqual(learning_candidates._hash(staged), record["candidate_hash"])
                        self.assertEqual(commands, command)
                        self.assertEqual((staged / "scripts" / "output.py").stat().st_mode & 0o777, 0o444)
                        if source:
                            self.assertEqual(learning_candidates._hash(frozen), before)
                        else:
                            self.assertEqual(list(frozen.iterdir()), [])

                    gate.side_effect = check_copy
                    applied = learning_candidates.apply_candidate(**apply, manual=True, allowed_tests=command)
                self.assertEqual(applied["code_verification"], "passed")
                self.assertEqual(learning_candidates._hash(target), record["candidate_hash"])
                learning_candidates.rollback_candidate(candidate_id=record["id"], state_dir=state)
                self.assertEqual(learning_candidates._hash(target) if target.exists() else None, before)

    def test_promotion_guard_releases_before_native_catalog_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.stage(root)
            events = []

            @contextmanager
            def guard():
                events.append('entered')
                try:
                    yield
                finally:
                    events.append('released')

            def probe(path, *, harness):
                self.assertEqual(['entered', 'released'], events)
                return {'harness': harness, 'path': str(path),
                        'hash': learning_candidates._hash(path)}

            applied = learning_candidates.apply_candidate(
                candidate_id=record['id'], state_dir=root / 'state', project_root=root / 'project',
                manual=True, harness='codex', catalog_probe=probe, promotion_guard=guard,
            )
            self.assertEqual('applied_manual', applied['status'])

    def test_new_publish_recovers_after_crash_immediately_after_atomic_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / "project" / ".agents" / "skills"
            other_catalog = root / "project" / ".codex" / "skills"
            roots = [catalog, other_catalog]
            record = self.stage(root, collision_roots=roots)
            rename = learning_candidates._rename_noreplace
            apply = dict(candidate_id=record["id"], state_dir=root / "state",
                         project_root=root / "project", manual=True, collision_roots=roots)

            def rename_then_crash(source, destination):
                rename(source, destination)
                raise RuntimeError("simulated process loss")

            with patch.object(learning_candidates, "_rename_noreplace", side_effect=rename_then_crash):
                with self.assertRaisesRegex(RuntimeError, "simulated process loss"):
                    learning_candidates.apply_candidate(**apply)
            target = Path(record["target_path"])
            self.assertEqual(learning_candidates._hash(target), record["candidate_hash"])
            shadow = self.tree(other_catalog / record["name"], "unrelated\n")
            with self.assertRaisesRegex(ValueError, "candidate_collision"):
                learning_candidates.apply_candidate(**apply)
            self.assertEqual("unrelated\n", (shadow / "SKILL.md").read_text())
            (shadow / "SKILL.md").unlink()
            shadow.rmdir()
            skill = target / "SKILL.md"
            content = skill.read_bytes()
            skill.write_text("user edits\n")
            with self.assertRaisesRegex(ValueError, "candidate_collision"):
                learning_candidates.apply_candidate(**apply)
            self.assertEqual("user edits\n", skill.read_text())
            skill.write_bytes(content)
            reconciled = learning_candidates.apply_candidate(**apply)
            self.assertEqual(reconciled["status"], "applied_manual_unverified")
            self.assertFalse(reconciled["promotion"]["pending"])

    def test_reflect_archive_consent_is_checked_before_new_tree_renames(self):
        for retry in (False, True):
            with self.subTest(retry=retry), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                record = self.stage(root)
                record["lesson"] = {"lesson_id": "lesson-fixture"}
                record = learning_candidates._save_candidate(
                    root / "state", record["id"], record, record["record_revision"])
                target = Path(record["target_path"])
                if retry:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    staged = target.parent / f".{target.name}.candidate-fixture"
                    import shutil

                    shutil.copytree(Path(record["candidate_path"]), staged)
                    learning_candidates._apply_mode_map(staged, record["candidate_modes_map"])
                    from scripts.learning_promotion import directory_identity
                    record["promotion"] = {
                        "source": str(target.absolute()), "after_hash": record["candidate_hash"],
                        "created": True, "pending": True, "stage_path": str(staged),
                        "directory_identity": directory_identity(staged),
                        "pending_catalog": {"harness": "codex", "status": "pending"},
                    }
                    record["status"] = "applying"
                    record = learning_candidates._save_candidate(
                        root / "state", record["id"], record, record["record_revision"])

                history = ModuleType("scripts.learning_history")

                def require_current_archive_consent(project_root, state_dir, candidate_record):
                    self.assertFalse(target.exists(), "archive consent must run before publication")
                    self.assertEqual("lesson-fixture", candidate_record["lesson"]["lesson_id"])
                    raise ValueError("archive_consent_stale")

                history.require_current_archive_consent = require_current_archive_consent
                apply = dict(
                    candidate_id=record["id"], state_dir=root / "state", project_root=root / "project",
                    harness="codex", catalog_probe=lambda *_args, **_kwargs: {},
                    basic_review=lambda *_args: {},
                )
                with patch.dict("sys.modules", {"scripts.learning_history": history}):
                    with self.assertRaisesRegex(ValueError, "archive_consent_stale"):
                        learning_candidates.apply_candidate(**apply)
                self.assertFalse(target.exists())
                self.assertEqual(learning_candidates._hash(Path(record["candidate_path"])),
                                 record["candidate_hash"])

    def test_atomic_publish_collision_keeps_unrelated_shadow_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.stage(root)
            target = Path(record["target_path"])
            rename = learning_candidates._rename_noreplace

            def race_with_unrelated_skill(source, destination):
                destination.mkdir(parents=True)
                (destination / "SKILL.md").write_text("unrelated shadow\n")
                return rename(source, destination)

            with patch.object(learning_candidates, "_rename_noreplace", side_effect=race_with_unrelated_skill):
                with self.assertRaises(FileExistsError):
                    learning_candidates.apply_candidate(candidate_id=record["id"], state_dir=root / "state",
                                                        project_root=root / "project", manual=True)
            self.assertEqual((target / "SKILL.md").read_text(), "unrelated shadow\n")

    def test_verify_cannot_clobber_concurrent_apply_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.stage(root)

            def fake_quality(skill, evals, workspace, model, **kwargs):
                learning_candidates.apply_candidate(candidate_id=record["id"], state_dir=root / "state",
                                                    project_root=root / "project", manual=True)
                return self.quality_report(skill, workspace)

            with self.assertRaisesRegex(ValueError, "candidate_state_conflict"):
                learning_candidates.verify_candidate(
                    candidate_id=record["id"], state_dir=root / "state", evals=root / "evals.json",
                    model="mock", workspace=root / "fresh-workspace", run_quality=fake_quality,
                    render_review=self.render_review)
            latest, _ = learning_candidates.load_candidate(candidate_id=record["id"], state_dir=root / "state")
            self.assertEqual(latest["status"], "applied_manual_unverified")

    def test_auto_apply_rejects_mutated_benchmark_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.stage(root)

            def fake_quality(skill, evals, workspace, model, **kwargs):
                return self.quality_report(skill, workspace)

            verified = learning_candidates.verify_candidate(
                candidate_id=record["id"], state_dir=root / "state", evals=root / "evals.json",
                model="mock", workspace=root / "fresh-workspace", run_quality=fake_quality,
                render_review=self.render_review)
            self.assertTrue(verified["trusted_pass"])
            (root / "fresh-workspace" / "benchmark.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "candidate_verification_required"):
                learning_candidates.apply_candidate(
                    candidate_id=record["id"], state_dir=root / "state", project_root=root / "project",
                    harness="codex", catalog_probe=lambda target, harness: {
                        "harness": harness, "path": str(target), "hash": learning_candidates._hash(target)})

    def test_name_collision_across_configured_harness_roots_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shadow = self.tree(root / "other-harness" / "Demo", "shadow\n")
            with self.assertRaisesRegex(ValueError, "candidate_collision"):
                self.stage(root, collision_roots=[shadow.parent])

    def test_new_target_collision_is_denied_even_for_manual_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.stage(root)
            target = root / "project" / ".agents" / "skills" / "demo"
            self.tree(target, "pre-existing\n")
            with self.assertRaisesRegex(ValueError, "candidate_collision"):
                learning_candidates.apply_candidate(candidate_id=record["id"], state_dir=root / "state",
                                                    project_root=root / "project", manual=True)

    def test_revision_uses_atomic_promotion_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = self.tree(root / "project" / ".agents" / "skills" / "demo", "before\n")
            content = self.tree(root / "proposal", "after\n")
            record = learning_candidates.stage_candidate(
                content_path=content, state_dir=root / "state", project_root=root / "project",
                name="demo", kind="revision", source_path=target, candidate_id="revision-1",
                collision_roots=[target.parent])
            applied = learning_candidates.apply_candidate(candidate_id=record["id"], state_dir=root / "state",
                                                           project_root=root / "project", manual=True)
            self.assertEqual((target / "SKILL.md").read_text(), "after\n")
            learning_candidates.rollback_candidate(candidate_id=record["id"], state_dir=root / "state")
            self.assertEqual((target / "SKILL.md").read_text(), "before\n")
            self.assertTrue(applied["promotion"]["backup"])

    def test_revision_verification_binds_source_hash_and_native_proof(self):
        self._verified_revision(interrupt=False)

    def test_catalog_recovery_checks_the_review_without_repeating_the_swap(self):
        self._verified_revision(interrupt=True)

    def _verified_revision(self, *, interrupt):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "project").mkdir()
            target = self.tree(root / "project" / ".agents" / "skills" / "demo", "before\n")
            content = self.tree(root / "proposal", "after\n")
            record = learning_candidates.stage_candidate(
                content_path=content, state_dir=root / "state", project_root=root / "project",
                name="demo", kind="revision", source_path=target, candidate_id="revision-verified",
                collision_roots=[target.parent])

            def fake_quality(skill, evals, workspace, model, **kwargs):
                return self.quality_report(skill, workspace, previous=kwargs["previous"])

            verified = learning_candidates.verify_candidate(
                candidate_id=record["id"], state_dir=root / "state", evals=root / "evals.json",
                model="mock", workspace=root / "fresh-workspace", run_quality=fake_quality,
                render_review=self.render_review)
            self.assertTrue(verified["trusted_pass"])

            def independent_review(source, snapshot, candidate_record, receipt):
                binding = dict(source_hash=candidate_record['source_hash'],
                               candidate_hash=candidate_record['candidate_hash'],
                               policy_hash='candidate-fixture-policy')
                if receipt is not None:
                    verify_receipt(receipt, source, snapshot, **binding)
                    return receipt
                return review_revision(source, snapshot, reviewer=approve, **binding)

            options = dict(
                candidate_id=record["id"], state_dir=root / "state", project_root=root / "project",
                harness="codex", catalog_probe=lambda path, harness: {
                    "harness": harness, "path": str(path), "hash": learning_candidates._hash(path)})
            with self.assertRaisesRegex(ValueError, "revision_review_required"):
                learning_candidates.apply_candidate(**options)
            self.assertEqual((target / "SKILL.md").read_text(), "before\n")
            if interrupt:
                def stop_probe(*args, **kwargs):
                    raise KeyboardInterrupt

                with self.assertRaises(KeyboardInterrupt):
                    learning_candidates.apply_candidate(
                        **{**options, "catalog_probe": stop_probe}, revision_review=independent_review)
                path = learning_candidates._candidate_dir(root / "state", record["id"]) / "candidate.json"
                saved = path.read_bytes()
                changed = json.loads(saved)
                self.assertEqual(changed["status"], "applying")
                self.assertFalse(changed["promotion"]["pending"])
                changed["revision_review"]["receipt_hash"] = "broken"
                path.write_text(json.dumps(changed))
                with self.assertRaisesRegex(ValueError, "receipt integrity"):
                    learning_candidates.apply_candidate(**options, revision_review=independent_review)
                path.write_bytes(saved)
                self.enterContext(patch.object(learning_candidates.learning_promotion, "promote",
                                               side_effect=AssertionError("repeated swap")))
            applied = learning_candidates.apply_candidate(**options, revision_review=independent_review)
            self.assertEqual(applied["status"], "applied_verified")
            self.assertEqual((target / "SKILL.md").read_text(), "after\n")
            learning_candidates.rollback_candidate(candidate_id=record["id"], state_dir=root / "state")
            self.assertEqual((target / "SKILL.md").read_text(), "before\n")

    def test_revision_supports_approved_local_source_roots_and_preserves_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            source = self.tree(project / ".codex" / "skills" / "category" / "demo", "before\n")
            (source / "assets").mkdir()
            (source / "assets" / "guide.txt").write_text("preserved")
            proposal = self.tree(root / "proposal", "after\n")
            (proposal / "evals").mkdir()
            (proposal / "evals" / "evals.json").write_text("[]")
            record = learning_candidates.stage_candidate(
                content_path=proposal, state_dir=root / "state", project_root=project,
                name="demo", kind="revision", source_path=source, candidate_id="local-root")
            candidate = Path(record["candidate_path"])
            self.assertEqual(Path(record["target_path"]).parent.resolve(), source.parent.resolve())
            self.assertEqual((candidate / "assets" / "guide.txt").read_text(), "preserved")
            self.assertTrue((candidate / "evals" / "evals.json").is_file())
            self.assertNotEqual(record["candidate_hash"], record["candidate_eval_hash"])

    def test_verify_requires_fresh_bound_controlled_pass_before_auto_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.stage(root)

            def fake_quality(skill, evals, workspace, model, **kwargs):
                return self.quality_report(skill, workspace)

            checked = learning_candidates.verify_candidate(
                candidate_id=record["id"], state_dir=root / "state", evals=root / "evals.json",
                model="mock", workspace=root / "fresh-workspace", run_quality=fake_quality,
                render_review=self.render_review)
            self.assertTrue(checked["trusted_pass"])
            result = learning_candidates.apply_candidate(candidate_id=record["id"], state_dir=root / "state",
                                                         project_root=root / "project", harness="codex",
                                                         catalog_probe=lambda target, harness: {
                                                             "harness": harness, "path": str(target),
                                                             "hash": learning_candidates._hash(target)})
            self.assertEqual(result["status"], "applied_verified")

    def test_uncontrolled_or_hash_mismatched_report_never_auto_applies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.stage(root)

            def fake_quality(skill, evals, workspace, model, **kwargs):
                return self.quality_report(skill, workspace, controlled=False)

            checked = learning_candidates.verify_candidate(
                candidate_id=record["id"], state_dir=root / "state", evals=root / "evals.json",
                model="mock", workspace=root / "fresh-workspace", run_quality=fake_quality,
                render_review=self.render_review)
            self.assertFalse(checked["trusted_pass"])
            with self.assertRaisesRegex(ValueError, "candidate_verification_required"):
                learning_candidates.apply_candidate(candidate_id=record["id"], state_dir=root / "state",
                                                    project_root=root / "project")

    def test_candidate_must_not_regress_any_individual_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.stage(root)

            def fake_quality(skill, evals, workspace, model, **kwargs):
                return self.quality_report(skill, workspace,
                                           checks=[("gain", False, True, "deterministic"),
                                                   ("regression", True, False, "judge")])

            result = learning_candidates.verify_candidate(
                candidate_id=record["id"], state_dir=root / "state", evals=root / "evals.json",
                model="mock", workspace=root / "fresh-workspace", run_quality=fake_quality,
                render_review=self.render_review)
            self.assertFalse(result["trusted_pass"])
            self.assertEqual(result["reason"], "candidate_regressed_check_results")

    def test_auto_apply_requires_complete_baseline_arm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.stage(root)

            def fake_quality(skill, evals, workspace, model, **kwargs):
                return self.quality_report(skill, workspace, include_baseline=False)

            result = learning_candidates.verify_candidate(
                candidate_id=record["id"], state_dir=root / "state", evals=root / "evals.json",
                model="mock", workspace=root / "fresh-workspace", run_quality=fake_quality,
                render_review=self.render_review)
            self.assertFalse(result["trusted_pass"])
            self.assertEqual(result["reason"], "evaluation_has_no_complete_baseline_arm")

    def test_catalog_probe_mismatch_rolls_back_automatic_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = self.stage(root)

            def fake_quality(skill, evals, workspace, model, **kwargs):
                return self.quality_report(skill, workspace)

            learning_candidates.verify_candidate(
                candidate_id=record["id"], state_dir=root / "state", evals=root / "evals.json",
                model="mock", workspace=root / "fresh-workspace", run_quality=fake_quality,
                render_review=self.render_review)
            with self.assertRaisesRegex(ValueError, "promotion rolled back"):
                learning_candidates.apply_candidate(
                    candidate_id=record["id"], state_dir=root / "state", project_root=root / "project",
                    harness="codex",
                    catalog_probe=lambda target, harness: {"harness": harness, "path": str(target), "hash": "wrong"})
            self.assertFalse(Path(record["target_path"]).exists())

    def test_target_outside_approved_project_or_home_scope_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            content = self.tree(root / "proposal", "candidate\n")
            (root / "project").mkdir()
            with self.assertRaisesRegex(ValueError, "candidate_scope_denied"):
                learning_candidates.stage_candidate(
                    content_path=content, state_dir=root / "state", project_root=root / "project",
                    name="demo", target_root=root / "arbitrary", candidate_id="outside")

    def test_full_review_renders_real_run_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "quality-workspace"
            run = workspace / "eval-case-a" / "with_skill" / "run-001"
            (run / "outputs").mkdir(parents=True)
            (run / "outputs" / "evidence.txt").write_text("observed run evidence")
            (run / "run.json").write_text(json.dumps({"run_id": "fresh-run", "status": "completed"}))
            (workspace / "benchmark.json").write_text(json.dumps({"runs": []}))
            review = learning_candidates.render_quality_review(workspace)
            html = review.read_text(encoding="utf-8")
            self.assertIn("evidence.txt", html)
            self.assertIn("observed run evidence", html)

    def test_opencode_catalog_probe_uses_isolated_native_service_and_exact_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = self.tree(root / "project" / ".agents" / "skills" / "demo", "candidate\n")
            cli = root / "opencode-cli"
            cli.write_text("synthetic executable")
            cli.chmod(0o700)
            node = root / "node"
            node.write_text("synthetic node executable")
            node.chmod(0o700)
            calls = []

            class FakeService:
                def __init__(self):
                    read_fd, write_fd = os.pipe()
                    os.write(write_fd, b"server password disposable\nserver listening on http://127.0.0.1:4312\n")
                    os.close(write_fd)
                    self.stdout = os.fdopen(read_fd, "rb")
                    self.stopped = False

                def poll(self):
                    return 0 if self.stopped else None

                def terminate(self):
                    self.stopped = True
                    self.stdout.close()

                def wait(self, timeout=None):
                    return 0

            def run(command, **kwargs):
                calls.append((command, kwargs))
                if command[-2:] == ["init", "--quiet"]:
                    self.assertEqual(Path(kwargs["cwd"]).name, "project")
                    return type("Completed", (), {"returncode": 0, "stdout": "", "stderr": ""})()
                if command[-1] == "--version":
                    return type("Completed", (), {"returncode": 0, "stdout": "2.2.7", "stderr": ""})()
                request = json.loads(Path(command[-1]).read_text())
                isolated_project = Path(request["directory"])
                config = json.loads((isolated_project / "opencode.json").read_text())
                self.assertEqual(config["plugins"], ["-*", "opencode.skill", "opencode.config.skill",
                                                      "opencode.config.compatibility", "opencode.vcs.git"])
                self.assertNotIn("skills", config)
                link = isolated_project / target.resolve().relative_to((root / "project").resolve())
                self.assertTrue(link.is_symlink())
                self.assertEqual((link / "SKILL.md").resolve(), (target / "SKILL.md").resolve())
                self.assertEqual(Path(request["directory"]).name, "project")
                self.assertNotEqual(Path(request["directory"]).resolve(), root / "project")
                self.assertEqual(kwargs["env"]["SKILLCRAFT_SERVER"].split("://", 1)[0], "http")
                self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
                self.assertNotIn("NODE_OPTIONS", kwargs["env"])
                output = Path(request["output"])
                output.mkdir(parents=True)
                (output / "environment.json").write_text(json.dumps({
                    "server_version": "2.2.7",
                    "candidate": {"path": str(target / "SKILL.md"),
                                  "realpath": str((target / "SKILL.md").resolve()), "autoinvoke": True},
                    "plugins": ["opencode.skill"],
                }))
                return type("Completed", (), {"returncode": 0, "stdout": "", "stderr": ""})()

            original_is_file = Path.is_file

            def runner_dependency_is_file(path):
                if path.name == "tsx" and "opencode-runner" in path.parts:
                    return True
                return original_is_file(path)

            with (patch.dict(os.environ, {"SKILLCRAFT_SERVER": "https://existing.invalid",
                                          "SKILLCRAFT_HEADERS": "{}", "OPENAI_API_KEY": "secret",
                                          "NODE_OPTIONS": "--require unsafe.js",
                                          "SKILLCRAFT_OPENCODE_BINARY": str(cli)}),
                  patch("shutil.which", side_effect={"git": "/usr/bin/git", "node": str(node)}.get),
                  patch.object(Path, "is_file", new=runner_dependency_is_file),
                  patch("subprocess.run", side_effect=run),
                  patch("subprocess.Popen", return_value=FakeService()),
                  patch.object(learning_candidates, "_configured_model",
                               return_value={"providerID": "openai", "id": "demo"})):
                evidence = learning_candidates._probe_opencode(root / "project", target,
                                                               {"opencode": "openai/demo"})

            self.assertEqual(len(calls), 3)
            self.assertEqual(calls[1][0], [str(cli.resolve()), "--version"])
            self.assertEqual(evidence["cli_path"], str(cli.resolve()))
            self.assertEqual(evidence["cli_version"], "2.2.7")
            self.assertTrue(evidence["isolated_profile"])
            self.assertEqual(evidence["catalog_source"], ".agents/skills")

    def test_catalog_rejects_project_runtime_before_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            target = self.tree(root / ".agents" / "skills" / "demo", "candidate\n")
            cli = root / "opencode-cli"
            cli.write_text("synthetic executable")
            cli.chmod(0o700)
            actual_is_file = Path.is_file

            def runner_dependency_is_file(path):
                return path.name == "tsx" or actual_is_file(path)

            with (patch.dict(os.environ, {"SKILLCRAFT_OPENCODE_BINARY": str(cli), "SKILLCRAFT_CODEX": str(cli)}),
                  patch("shutil.which", return_value=str(cli)),
                  patch.object(Path, "is_file", new=runner_dependency_is_file),
                  patch("subprocess.run", side_effect=AssertionError("native command called")) as run,
                  patch("subprocess.Popen") as popen):
                for harness in ("opencode", "codex"):
                    with self.subTest(harness=harness):
                        probe = learning_candidates.native_catalog_probe(root, harness)
                        with self.assertRaisesRegex(RuntimeError, "inside the enrolled project"):
                            probe(target, harness=harness)
            run.assert_not_called()
            popen.assert_not_called()

    def test_opencode_catalog_probe_fails_closed_for_unsupported_skill_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            target = self.tree(root / ".codex" / "skills" / "demo", "candidate\n")
            cli = Path(tmp) / "opencode-cli"
            cli.write_text("synthetic executable")
            with (patch.dict(os.environ, {"SKILLCRAFT_OPENCODE_BINARY": str(cli)}),
                  patch("shutil.which", return_value=None),
                  patch("subprocess.run") as run,
                  patch("subprocess.Popen") as popen):
                with self.assertRaisesRegex(RuntimeError, "unsupported_target"):
                    learning_candidates._probe_opencode(root, target, {})
            run.assert_not_called()
            popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
