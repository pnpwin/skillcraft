import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import approved_binary, learning, learning_observations, learning_promotion, learning_worker
from scripts.learning_revision_review import review_revision
from tests.revision_review_fixtures import approve


class ScheduledPublicationRecovery(unittest.TestCase):
    def setUp(self):
        # These fixtures exercise catalog evidence and filesystem receipts in
        # isolation. The scheduler crash tests use an enrolled owner policy.
        self.enterContext(patch.object(learning_worker, '_require_scheduled_catalog_approval'))
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        for statement in learning_observations.SCHEMA.split(";"):
            if statement.strip():
                self.db.execute(statement)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_protected_case_commit_is_idempotent_and_hash_bound(self):
        active = self.root / "skill"
        active.mkdir()
        (active / "SKILL.md").write_text("candidate", encoding="utf-8")
        active_hash = learning_promotion._tree_hash(active)
        attempt = self.root / "attempt"
        attempt.mkdir()
        source = str(active.resolve())
        cases = [{"id": "case-1", "group": "family-1", "protect": True,
                  "prompt": "Make the expected file", "checks": []}]
        intent = {"schema_version": 1, "source": source, "name": "example",
                  "before_hash": "before", "after_hash": active_hash,
                  "passed_ab": True, "protected_cases": cases}
        (attempt / "activation-intent.json").write_text(json.dumps(intent), encoding="utf-8")
        promotion = {"source": source, "before_hash": "before", "after_hash": active_hash}

        learning_worker._commit_activation_cases(self.db, "example", active_hash, attempt, promotion)
        learning_worker._commit_activation_cases(self.db, "example", active_hash, attempt, promotion)

        rows = self.db.execute("SELECT * FROM protected_session_cases").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["payload"])["id"], "case-1")
        self.assertEqual(self.db.execute("SELECT version FROM protected_session_cases").fetchone()[0], active_hash)

        with self.assertRaisesRegex(ValueError, "does not match"):
            learning_worker._commit_activation_cases(
                self.db, "example", "third-hash", attempt,
                {**promotion, "after_hash": "third-hash"})

    def test_scheduled_script_publication_commits_private_session_intent_idempotently(self):
        source = self.root / "project" / ".agents" / "skills" / "example"
        source.mkdir(parents=True)
        attempt = self.root / "attempt"
        attempt.mkdir()
        candidate_hash = "candidate-hash"
        case = {"id": "session-success", "group": "session-family", "protect": True,
                "prompt": "Keep the successful session behavior.", "checks": []}
        intent = {"schema_version": 1, "source": str(source.resolve()), "name": "example",
                  "before_hash": "before-hash", "after_hash": candidate_hash,
                  "passed_ab": False, "protected_cases": [case]}
        (attempt / "activation-intent.json").write_text(json.dumps(intent), encoding="utf-8")
        report = {"scheduled": True, "skill": "example", "source_canonical": str(source.resolve()),
                  "before": "before-hash", "candidate_hash": candidate_hash, "status": "publishing_script"}
        candidate = {"candidate_hash": candidate_hash}
        config, settings = {}, {}
        publication = {"status": "applied_checked", "candidate_hash": candidate_hash,
                       "script_ab": {"status": "passed"}}

        with patch("scripts.learning_script_apply.publish_script_draft", return_value=publication):
            learning_worker.finish_scheduled_script_publication(
                config, settings, candidate, report, db=self.db, name="example", attempt=attempt)
            report["status"] = "publishing_script"
            learning_worker.finish_scheduled_script_publication(
                config, settings, candidate, report, db=self.db, name="example", attempt=attempt)

        rows = self.db.execute("SELECT version,payload FROM protected_session_cases").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(candidate_hash, rows[0]["version"])
        self.assertEqual("session-success", json.loads(rows[0]["payload"])["id"])
        self.assertTrue(json.loads((attempt / "activation-intent.json").read_text(encoding="utf-8"))["passed_ab"])

        learning_observations.write_observation(
            self.db, "codex", "session", "turn", "event", "failure", "topic", "new-training-family",
            bindings={"example": candidate_hash}, details={
                "proof": {"session_fixture_hashes": {}},
                "case": {"prompt": "Resolve the new training failure.",
                         "expectations": ["Create the expected output"],
                         "checks": [{"type": "exists", "text": "Output exists", "file": "result.txt"}],
                         "files": []},
            },
        )
        train, holdout = learning_worker._scheduled_session_inputs(
            {}, self.db, "example", candidate_hash,
            [{"independent": "new-training-family", "reproducible": True, "kind": "failure"}],
        )
        self.assertIn("new-training-family", {case["group"] for case in train})
        self.assertIn("session-success", {case["id"] for case in holdout})

        rejected_attempt = self.root / "rejected-attempt"
        rejected_attempt.mkdir()
        (rejected_attempt / "activation-intent.json").write_text(json.dumps(intent), encoding="utf-8")
        report["status"] = "publishing_script"
        report["candidate_hash"] = candidate_hash
        with (patch("scripts.learning_script_apply.publish_script_draft",
                    return_value={"status": "applied_checked", "candidate_hash": candidate_hash}),
              self.assertRaisesRegex(ValueError, "successful text-only script A/B")):
            learning_worker.finish_scheduled_script_publication(
                config, settings, candidate, report, db=self.db, name="example", attempt=rejected_attempt)
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM protected_session_cases").fetchone()[0])

    def test_recovery_of_active_candidate_finishes_catalog_and_case_commit(self):
        project = self.root / "project"
        source = project / ".agents" / "skills" / "example"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text("before", encoding="utf-8")
        source = source.resolve()
        before_hash = learning_promotion._tree_hash(source)
        candidate = self.root / "candidate"
        candidate.mkdir()
        (candidate / "SKILL.md").write_text("after", encoding="utf-8")
        after_hash = learning_promotion._tree_hash(candidate)
        state = self.root / "state"
        promotion = learning_promotion.promote(source, candidate, before_hash, state,
                                               expected_candidate_hash=after_hash, track_directory_identity=True)
        attempt = self.root / "attempt"
        attempt.mkdir()
        cases = [{"id": "approved-case", "group": "approved-family", "protect": True,
                  "prompt": "Make the expected file", "checks": []}]
        intent = {"schema_version": 1, "source": str(source.resolve()), "name": "example",
                  "before_hash": before_hash, "after_hash": after_hash, "passed_ab": True,
                  "protected_cases": cases}
        (attempt / "activation-intent.json").write_text(json.dumps(intent), encoding="utf-8")
        report = {"skill": "example", "source": str(source), "source_canonical": str(source.resolve()),
                  "scheduled": True, "policy_hash": "policy", "candidate": str(candidate),
                  "candidate_hash": after_hash, "status": "verifying_catalog", "promotion": promotion}
        (attempt / "report.json").write_text(json.dumps(report), encoding="utf-8")
        (attempt / "promotion.json").write_text(json.dumps(promotion), encoding="utf-8")
        config = {"root": project, "state": state, "fingerprint": "policy"}
        settings = {"source": ".agents/skills/example", "harnesses": {"codex": {"model": "unused"}}}

        def catalog_probe(_root, harness, _models):
            return lambda target, **_kwargs: {
                "harness": harness, "path": str(target.resolve()),
                "hash": learning_promotion._tree_hash(target), "enabled": True,
            }

        with patch("scripts.learning_candidates.native_catalog_probe", side_effect=catalog_probe), \
                patch("scripts.learning_worker.source_identity", return_value=(source, False)):
            status = learning_worker.recover_attempt(attempt, source, state, config=config,
                                                     settings=settings, db=self.db, name="example")

        self.assertEqual(status, "applied", report)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM protected_session_cases").fetchone()[0], 1)
        self.assertEqual(learning_promotion._tree_hash(source), after_hash)

    def test_verified_intent_recovers_before_publication_without_new_cases(self):
        source = self.root.resolve() / "project/.agents/skills/example"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text("before")
        attempt = self.root / "state/revisions/1/example"
        candidate = attempt / "candidate/example"
        candidate.mkdir(parents=True)
        (candidate / "SKILL.md").write_text("after")
        before = learning_promotion._tree_hash(source)
        after = learning_promotion._tree_hash(candidate)
        intent = {
            "source": str(source), "before_hash": before, "after_hash": after, "policy_hash": "policy",
            "passed_ab": True, "trigger_validation": "passed", "auto_apply": True,
            "candidate_modes": learning_promotion.tree_modes(candidate),
            "protected_cases": [{"group": "held", "id": "hold", "protect": True}],
        }
        report = {
            "skill": "example", "scheduled": True, "policy_hash": "policy", "status": "qualified",
            "candidate": str(candidate), "source_canonical": str(source),
            "source_modes": learning_promotion.tree_modes(source),
        }
        (attempt / "activation-intent.json").write_text(json.dumps(intent))
        (attempt / "report.json").write_text(json.dumps(report))
        config = {"root": self.root / "project", "state": self.root / "state", "fingerprint": "policy"}
        settings = {"auto_apply": True, "harnesses": {"codex": {"model": "unused"}}}
        probe = lambda target, **kwargs: {"harness": kwargs["harness"], "enabled": True,
                                          "path": str(target), "hash": after}
        with (patch("scripts.learning_worker.require_model_approval", return_value={}),
              patch("scripts.learning_worker.approval_still_current", return_value=True),
              patch("scripts.learning_worker.source_identity", return_value=(source, False)),
              patch("scripts.learning_candidates.native_catalog_probe", return_value=probe),
              patch("scripts.learning_worker.run_model") as model):
            self.assertEqual(learning_worker.recover_attempt(
                attempt, source, config["state"], config=config, settings=settings, db=self.db,
                name="example"), "blocked")
            self.assertEqual(learning_promotion._tree_hash(source), before)
            report['revision_review'] = review_revision(source, candidate, source_hash=before, candidate_hash=after,
                                                        policy_hash=config['fingerprint'], reviewer=approve)
            (attempt / "report.json").write_text(json.dumps(report))
            with patch.object(learning_promotion, '_atomic_exchange', side_effect=OSError('interrupted')):
                with self.assertRaisesRegex(OSError, 'interrupted'):
                    learning_promotion.promote(source, candidate, before, config['state'],
                                               record_path=attempt / 'promotion.json')
            file = candidate / 'SKILL.md'
            mode = file.stat().st_mode & 0o777
            file.chmod(mode ^ 0o020)
            self.assertEqual(learning_worker.recover_attempt(
                attempt, source, config["state"], config=config, settings=settings, db=self.db,
                name="example"), "blocked")
            self.assertEqual(learning_promotion._tree_hash(source), before)
            file.chmod(mode)
            for _ in range(2):
                self.assertEqual(learning_worker.recover_attempt(
                    attempt, source, config["state"], config=config, settings=settings, db=self.db,
                    name="example"), "applied", (attempt / "report.json").read_text())
            model.assert_not_called()
        self.assertEqual(learning_promotion._tree_hash(source), after)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM protected_session_cases").fetchone()[0], 1)

    def test_archives_only_verified_legacy_exchange_copies_and_keeps_recovery(self):
        project = self.root.resolve() / "project"
        source = project / ".agents/skills/example"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text("before")
        candidate = self.root / "draft"
        candidate.mkdir()
        (candidate / "SKILL.md").write_text("after")
        state = self.root.resolve() / "state"
        config = {"root": project, "state": state,
                  "skills": {"example": {"source": ".agents/skills/example"}}}
        attempt = state / "revisions/1/example"
        with patch.object(learning_promotion, "_exchange_parent", return_value=source.parent):
            record = learning_promotion.promote(
                source, candidate, learning_promotion._tree_hash(source), state,
                record_path=attempt / "promotion.json")
        legacy = Path(record["exchange_stage"])
        unrelated = source.parent / f".example.promotion-{'f' * 32}"
        unrelated.mkdir()
        (unrelated / "SKILL.md").write_text("third version")
        report = {"source_canonical": str(source), "promotion": record}
        (attempt / "report.json").write_text(json.dumps(report))
        with learning.connection(config) as db:
            db.execute("INSERT INTO checkpoints(witness,status) VALUES ('old','done')")
            db.execute("INSERT INTO revisions(checkpoint,skill,version,status,path) VALUES (1,?,?,?,?)",
                       ("example", record["before_hash"], "applied", str(attempt)))
        with patch.object(learning_worker, "source_identity", return_value=(source, False)):
            result = learning_worker.repair_legacy_exchanges(config)
            repeat = learning_worker.repair_legacy_exchanges(config)
        self.assertEqual([str(state / "exchanges" / legacy.name)], result["archived"])
        self.assertEqual([str(unrelated)], result["unverified"])
        self.assertFalse(legacy.exists())
        self.assertTrue(unrelated.is_dir())
        self.assertEqual([], repeat["archived"])
        self.assertTrue(learning_promotion.recover_exchange(source, record, state))
        self.assertEqual(record["after_hash"], learning_promotion._tree_hash(source))

    def test_catalog_failure_restores_prior_revision(self):
        source = self.root / "skill"
        source.mkdir()
        (source / "SKILL.md").write_text("before", encoding="utf-8")
        before_hash = learning_promotion._tree_hash(source)
        candidate = self.root / "candidate"
        candidate.mkdir()
        (candidate / "SKILL.md").write_text("after", encoding="utf-8")
        candidate_hash = learning_promotion._tree_hash(candidate)
        promotion = learning_promotion.promote(source, candidate, before_hash, self.root / "state",
                                               expected_candidate_hash=candidate_hash, track_directory_identity=True)
        report = {"policy_hash": "policy", "promotion": promotion}
        config = {"fingerprint": "policy", "root": self.root, "state": self.root / "state"}
        settings = {"harnesses": {"codex": {"model": "unused"}}}
        attempt = self.root / "attempt"
        attempt.mkdir()

        with patch("scripts.learning_candidates.native_catalog_probe",
                   return_value=lambda *_a, **kwargs: {"harness": kwargs["harness"]}):
            learning_worker.finish_scheduled_promotion(config, settings, source, report, attempt)

        self.assertEqual(report["status"], "blocked")
        self.assertEqual(learning_promotion._tree_hash(source), before_hash)

    def test_scheduled_catalog_uses_approved_codex_snapshot(self):
        for case in ('approved-per-skill', 'approved-automation', 'changed'):
            with self.subTest(case=case):
                root = self.root / case
                source = root / 'skill'
                source.mkdir(parents=True)
                (source / 'SKILL.md').write_text('before')
                before = learning_promotion._tree_hash(source)
                candidate = root / 'candidate'
                candidate.mkdir()
                (candidate / 'SKILL.md').write_text('after')
                after = learning_promotion._tree_hash(candidate)
                state = root / 'state'
                promotion = learning_promotion.promote(source, candidate, before, state, track_directory_identity=True)
                attempt = root / 'attempt'
                attempt.mkdir()
                binary = root / 'codex'
                enrolled_bytes = b'\x7fELF synthetic approved bytes'
                binary.write_bytes(enrolled_bytes)
                binary.chmod(0o700)
                approved = {'binary': approved_binary.describe(binary)}
                config = {'root': root, 'state': state, 'fingerprint': 'policy'}
                if case == 'approved-automation':
                    config['automation_inputs'] = approved
                else:
                    config['approval'] = {'example': approved}
                if case == 'changed':
                    binary.write_bytes(b'\x7fELF different synthetic bytes')
                report = {'policy_hash': 'policy', 'promotion': promotion}
                settings = {'harnesses': {'codex': {'model': 'unused', 'binary': str(binary)}}}

                def catalog_probe(*_args):
                    staged = Path(os.environ['SKILLCRAFT_CODEX'])
                    self.assertNotEqual(staged, binary)
                    self.assertEqual(staged.read_bytes(), enrolled_bytes)
                    return lambda path, **_kwargs: {'harness': 'codex', 'path': str(path), 'hash': after}

                with patch('scripts.learning_candidates.native_catalog_probe', side_effect=catalog_probe) as probe:
                    learning_worker.finish_scheduled_promotion(config, settings, source, report, attempt, name='example')
                if case == 'changed':
                    probe.assert_not_called()
                    self.assertEqual('blocked', report['status'])
                    self.assertIn('differs from owner approval', report['reason'])
                    self.assertEqual(before, learning_promotion._tree_hash(source))
                else:
                    probe.assert_called_once()
                    self.assertEqual('applied', report['status'])
                    self.assertEqual(after, learning_promotion._tree_hash(source))

    def test_interrupted_script_requires_identity_for_automatic_rollback(self):
        source = self.root / 'skill'
        source.mkdir()
        attempt = self.root / 'attempt'
        attempt.mkdir()
        candidate = {'id': 'example-id', 'name': 'example', 'status': 'applying',
                     'source_path': str(source), 'target_path': str(source),
                     'source_hash': 'before', 'candidate_hash': 'after'}
        report = {'scheduled': True, 'status': 'publishing_script', 'candidate_id': candidate['id'],
                  'policy_hash': 'previous', 'before': 'before', 'candidate_hash': 'after'}
        (attempt / 'report.json').write_text(json.dumps(report))
        with (patch.object(learning_worker, 'source_matches_report', return_value=True),
              patch('scripts.learning_candidates.load_candidate', return_value=(candidate, None)),
              patch('scripts.learning_candidates.rollback_candidate', side_effect=ValueError('changed')) as restore):
            status = learning_worker.recover_attempt(attempt, source, self.root / 'state', name='example',
                                                     config={'fingerprint': 'changed'}, settings={'auto_apply': False})
        self.assertEqual('blocked', status)
        self.assertIs(restore.call_args.kwargs.get('require_directory_identity'), True)

    def test_interrupted_catalog_rollback_does_not_adopt_an_identical_copy(self):
        import shutil

        source, candidate = self.root / 'skill', self.root / 'candidate'
        for path, text in ((source, 'before'), (candidate, 'after')):
            path.mkdir()
            (path / 'SKILL.md').write_text(text)
        state = self.root / 'state'
        promotion = learning_promotion.promote(source, candidate, learning_promotion._tree_hash(source),
                                               state, track_directory_identity=True)
        attempt = self.root / 'attempt'
        attempt.mkdir()
        receipt = learning_promotion.rollback(source, promotion, state, require_directory_identity=True,
                                              record_path=attempt / 'catalog-rollback.json')
        self.assertEqual(learning_promotion.directory_identity(source), receipt.get('directory_identity'))
        saved = self.root / 'previous'
        source.rename(saved)
        shutil.copytree(saved, source)
        before = source.stat().st_ino
        report = {'scheduled': True, 'promotion': promotion, 'policy_hash': 'old'}
        with self.assertRaisesRegex(ValueError, 'rollback_identity_mismatch'):
            learning_worker.finish_scheduled_promotion({'state': state}, {}, source, report, attempt)
        self.assertEqual(before, source.stat().st_ino)

        # A failed rollback check must not fall through to replaying the
        # original activation intent against an owner's identical replacement.
        staged = attempt / 'candidate'
        candidate.rename(staged)
        report.update(status='verifying_catalog', candidate=str(staged), source_canonical=str(source.resolve()))
        intent = {'before_hash': promotion['before_hash'], 'after_hash': promotion['after_hash'],
                  'candidate_modes': promotion['after_modes']}
        for filename, record in [('report', report), ('promotion', promotion), ('activation-intent', intent)]:
            (attempt / f'{filename}.json').write_text(json.dumps(record))
        with patch.object(learning_promotion, 'promote', side_effect=ValueError('unexpected promotion')) as activate:
            self.assertEqual('blocked', learning_worker.recover_attempt(attempt, source.resolve(), state))
            activate.assert_not_called()
        self.assertIn('rollback', json.loads((attempt / 'report.json').read_text())['reason'])
        self.assertEqual(before, source.stat().st_ino)

    def test_failed_scheduled_catalog_preserves_identical_owner_copy(self):
        import shutil

        source, candidate = self.root / 'skill', self.root / 'candidate'
        for path, text in ((source, 'before'), (candidate, 'after')):
            path.mkdir()
            (path / 'SKILL.md').write_text(text)
        config = {'fingerprint': 'policy', 'root': self.root, 'state': self.root / 'state'}
        promotion = learning_promotion.promote(source, candidate, learning_promotion._tree_hash(source),
                                               config['state'], track_directory_identity=True)
        report = {'scheduled': True, 'policy_hash': 'policy', 'promotion': promotion}
        installed = self.root / 'installed'
        source.rename(installed)
        shutil.copytree(installed, source)
        attempt = self.root / 'attempt'
        attempt.mkdir()
        settings = {'harnesses': {'codex': {'model': 'unused'}}}
        with (patch('scripts.learning_candidates.native_catalog_probe', side_effect=ValueError('unavailable')),
              self.assertRaisesRegex(ValueError, 'rollback_identity_mismatch')):
            learning_worker.finish_scheduled_promotion(config, settings, source, report, attempt)
        self.assertEqual(learning_promotion._tree_hash(installed), learning_promotion._tree_hash(source))

    def test_catalog_failure_preserves_external_third_hash(self):
        source = self.root / "skill"
        source.mkdir()
        (source / "SKILL.md").write_text("before", encoding="utf-8")
        before_hash = learning_promotion._tree_hash(source)
        candidate = self.root / "candidate"
        candidate.mkdir()
        (candidate / "SKILL.md").write_text("after", encoding="utf-8")
        promotion = learning_promotion.promote(source, candidate, before_hash, self.root / "state",
                                               track_directory_identity=True)
        (source / "SKILL.md").write_text("external edit", encoding="utf-8")
        external_hash = learning_promotion._tree_hash(source)
        report = {"policy_hash": "policy", "promotion": promotion}
        config = {"fingerprint": "policy", "root": self.root, "state": self.root / "state"}
        attempt = self.root / "attempt"
        attempt.mkdir()
        settings = {"harnesses": {"codex": {"model": "unused"}}}

        with patch("scripts.learning_candidates.native_catalog_probe",
                   return_value=lambda *_a, **kwargs: {"harness": kwargs["harness"]}):
            with self.assertRaisesRegex(ValueError, "rollback_hash_mismatch"):
                learning_worker.finish_scheduled_promotion(config, settings, source, report, attempt)

        self.assertEqual(learning_promotion._tree_hash(source), external_hash)


if __name__ == "__main__":
    unittest.main()
