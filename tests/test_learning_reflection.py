import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plugins/skillcraft/skills/skillcraft'))

from scripts import learning_reflection
from scripts.learning import SCHEMA as JOURNAL_SCHEMA
from scripts.learning_candidates import load_candidate
from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA
from scripts.utils import parse_frontmatter, tree_hash


class LearningReflectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name).resolve()
        self.home = base / "home"
        self.home.mkdir()
        self.root = base / "project"
        self.root.mkdir()
        self.state = base / "state"
        self.state.mkdir()
        self.home_patch = patch.object(Path, "home", return_value=self.home)
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)
        self.journal = self.state / "journal.sqlite"
        self.db = sqlite3.connect(self.journal)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(JOURNAL_SCHEMA)
        self.db.executescript(OBSERVATION_SCHEMA)
        self.db.executescript(learning_reflection.SCHEMA)
        self.addCleanup(self.db.close)
        self.config = {
            "root": self.root,
            "state": self.state,
            "scope": "project",
            "skills": {},
            "automation": {
                "create": True,
                "improve": True,
                "auto_apply": False,
                "reflect": True,
                "interval_days": 7,
                "max_candidates_per_batch": 3,
                "harnesses": {"codex": {"model": "offline-test-model"}},
            },
        }

    def add_turn(self, *, index=0, kind="correction", skill=None, version=None,
                 topic="meeting-actions", ambiguous=False, reviewed=True, prompt=None, excerpt=None):
        prompt = prompt or f"Create the meeting action list for scenario {index}."
        excerpt = excerpt or f"How to do it: preserve the owner label for scenario {index}."
        details = {"prompt": prompt, "answer": "The action list is ready."}
        if reviewed:
            details["review_turn"] = f"review-{index}"
        if ambiguous:
            details["ambiguous_use"] = True
        cursor = self.db.execute(
            "INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,independent,excerpt,details) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (f"witness-{index}", "codex", f"session-{index}", f"turn-{index}", kind, topic,
             skill, version, f"family-{index}", excerpt, json.dumps(details)),
        )
        self.db.commit()
        return self.db.execute("SELECT * FROM observations WHERE id=?", (cursor.lastrowid,)).fetchone()

    def proposal(self, row, *, name="meeting-actions", matches=None, old_text="", new_text="",
                 decision="draft", script_changes=None, reference_changes=None):
        skill_md = (
            "---\nname: meeting-actions\ndescription: Create an action list from meeting notes.\n---\n"
            "# Steps\n\n1. Preserve each owner label.\n"
        ) if not matches else ""
        proposal = {
            "decision": decision,
            "reason": "The correction states a reusable rule.",
            "applies_when": "When preparing a meeting action list.",
            "rule": "Preserve the owner label for each action.",
            "matches": matches or [],
            "source_ids": [row["id"]],
            "name": name if not matches else "",
            "skill_md": skill_md,
            "old_text": old_text,
            "new_text": new_text,
        }
        if script_changes is not None:
            proposal["script_changes"] = script_changes
        if reference_changes is not None:
            proposal["reference_changes"] = reference_changes
        return proposal

    def fake_model(self, proposal, calls):
        def run_model(prompt, output, model, **kwargs):
            schema = kwargs["output_schema"]
            self.assertCountEqual(schema["required"], schema["properties"])
            if kwargs.get("text_only"):
                self.assertTrue({'script_changes', 'reference_changes'} & set(schema["properties"])
                                or "Historical context can suggest a draft" in prompt)
            calls.append((prompt, output, model, kwargs))
            output.mkdir(parents=True, exist_ok=True)
            (output / "response.txt").write_text(json.dumps(proposal), encoding="utf-8")
            return {"status": "completed"}
        return run_model

    def reflect_with_model(self, row, proposal, calls, *, batch_id=17, slot="item-1"):
        with (patch("scripts.runtime.require_model_consent"),
              patch("scripts.runtime.run_model", side_effect=self.fake_model(proposal, calls)),
              patch("scripts.learning_worker.approved_runner", return_value=nullcontext())):
            return learning_reflection.reflect(self.config, self.db, row["topic"], [row], batch_id, slot)

    def historical_turn(self, *, index=0, excerpt="Remember this rule: Always preserve the owner label."):
        row = self.add_turn(index=index, kind="historical_context", excerpt=excerpt)
        details = json.loads(row["details"])
        details.update({"historical_context": True, "history_import": True,
                        "history_feedback_turn": f"feedback-{index}"})
        self.db.execute("UPDATE observations SET details=? WHERE id=?",
                        (json.dumps(details), row["id"]))
        self.db.commit()
        return self.db.execute("SELECT * FROM observations WHERE id=?", (row["id"],)).fetchone()

    def test_only_concrete_confirmed_signals_are_eligible_after_turn(self):
        cases = [
            ('success', 'I verified it works.', False),
            ('success', 'Подтверждаю, всё работает. Спасибо.', False),
            ('success', 'I verified it works. The checklist preserves unresolved owners.', True),
            ('correction', 'Correction: Always preserve the unresolved owner in the checklist.', True),
            ('correction', 'Correction: Perhaps always preserve the owner.', False),
            ('correction', 'Fix the header in this report.', False),
            ('tool', 'Always preserve the placeholder when there is no assignee.', False),
        ]
        for index, (kind, text, admitted) in enumerate(cases):
            with self.subTest(text=text):
                row = self.add_turn(index=index, kind=kind, excerpt=text)
                self.assertEqual(admitted, learning_reflection.early_evidence(row) is not None)
        ambiguous = self.add_turn(index=len(cases), ambiguous=True,
                                  excerpt='Always preserve the unresolved owner in the checklist.')
        self.assertIsNone(learning_reflection.early_evidence(ambiguous))

    def test_verified_artifact_check_is_concrete_without_freeform_expectations(self):
        row = dict(self.add_turn(kind='correction', reviewed=False))
        details = {'prompt': 'Build a checklist.', 'answer': 'Checklist generated.',
                   'proof': {'provenance': 'native', 'case_id': 'checklist', 'input_hash': 'input',
                             'artifacts': ['output']},
                   'case': {'checks': [{'text': 'Each row includes an owner.'}]}}
        row['details'] = json.dumps(details)
        result = learning_reflection.early_evidence(row)
        self.assertEqual('verified_result', result['kind'])
        self.assertEqual(['Each row includes an owner.'], result['verified_expectations'])
        details['proof']['provenance'] = 'manual'
        row['details'] = json.dumps(details)
        self.assertIsNone(learning_reflection.early_evidence(row))

    def test_generic_feedback_and_repeated_rule_do_not_block_checked_publication(self):
        self.config['activity_v1'] = True
        row = self.add_turn(excerpt='Correction: Always preserve open action owners in weekly summaries.')
        lesson = self.reflect_with_model(row, self.proposal(row), [])
        self.add_turn(index=1, kind='success', excerpt='I verified it works.')
        self.add_turn(index=2, excerpt='Correction! always preserve open action owners in weekly summaries!')
        self.assertIsNone(learning_reflection._publication_conflict(self.db, self.config, lesson))
        self.add_turn(index=3, excerpt='Correction: Always omit open action owners from weekly summaries.')
        self.assertEqual('A related correction or result is still waiting for reflection',
                         learning_reflection._publication_conflict(self.db, self.config, lesson))

    def test_observation_batch_is_bounded_to_six_turns_per_topic(self):
        for index in range(9):
            self.add_turn(index=index)
        planned = learning_reflection.plan(self.db, self.config, existing=[])
        self.assertEqual(1, len(planned))
        self.assertEqual("reflect", planned[0]["operation"])
        self.assertEqual(learning_reflection.MAX_TURNS, len(planned[0]["rows"]))
        self.assertEqual(list(range(1, 7)), [row["id"] for row in planned[0]["rows"]])

    def test_after_turn_initializes_lessons_in_existing_journal_before_due_date(self):
        from scripts.learning_after_turn import enqueue_observations
        from scripts.learning_batch import _ensure_schema, run_batch

        self.db.execute("DROP TABLE learning_lessons")
        _ensure_schema(self.db)
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        due_at = "2026-01-08T00:00:00Z"
        self.db.execute(
            "INSERT INTO learning_automation_schedule(id,next_due_at,last_started_at,updated_at) VALUES(1,?,?,?)",
            (due_at, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
        self.config["automation"]["ab_before_apply"] = True
        row = self.add_turn(excerpt="Correction: Always preserve the unresolved owner in the checklist.")
        queued, = enqueue_observations(self.db, [row], now=now)
        calls = []

        with (patch("scripts.runtime.run_model", side_effect=self.fake_model(self.proposal(row), calls)),
              patch("scripts.learning_worker.approved_runner", return_value=nullcontext())):
            result = run_batch(self.config, self.db, after_turn_id=queued["id"],
                               update=lambda *_: self.fail("Early Reflect must not run a scheduled update"), now=now)

        self.assertEqual("done", result["status"], result["items"])
        self.assertEqual("awaiting_review", result["items"][0]["result"]["status"])
        self.assertEqual(1, len(calls))
        lesson = self.db.execute("SELECT source_rows,candidate_id FROM learning_lessons").fetchone()
        self.assertEqual([row["id"]], json.loads(lesson["source_rows"]))
        self.assertEqual(result["items"][0]["result"]["candidate"]["candidate_id"], lesson["candidate_id"])
        self.assertEqual(due_at, self.db.execute("SELECT next_due_at FROM learning_automation_schedule").fetchone()[0])

    def test_repeated_lessons_with_shared_sources_get_separate_coverage_reviews(self):
        from scripts.learning_after_turn import REPEATED_WITNESS_PREFIX, ensure_schema
        from scripts.learning_batch import run_batch

        self.config['automation'].update(ab_before_apply=False, auto_apply=True)
        package = self.root / '.agents' / 'skills' / 'meeting-actions'
        package.mkdir(parents=True)
        body = 'Preserve the owner label for each action.'
        example = 'redis-cli -a fixture-private-password PING'
        markdown = package / 'SKILL.md'
        markdown.write_text('---\nname: meeting-actions\ndescription: Prepare meeting action lists.\n---\n\n'
                            + 'Keep the action list in the order of the meeting notes.\n' * 30
                            + example + '\n' + body + '\n',
                            encoding='utf-8')
        self.config['skills']['meeting-actions'] = {'source': str(package.relative_to(self.root))}
        rows = [self.historical_turn(index=index) for index in range(2)]
        ids = [row['id'] for row in rows]
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        ensure_schema(self.db)
        queues = []
        for rule in (body, 'Include the due date for each action.'):
            seed_id = sha256(rule.encode()).hexdigest()
            topic = 'repeated-history-' + seed_id[:16]
            learning_reflection._persist(self.db, seed_id, topic, rows,
                                         {'rule': rule, 'applies_when': 'Preparing a meeting action list.'})
            queues.append(self.db.execute(
                'INSERT INTO after_turn_queue(witness,topic,row_ids,source_harness,source_session,source_turn,'
                'created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)',
                (REPEATED_WITNESS_PREFIX + seed_id, topic, json.dumps(ids), 'codex', rows[0]['session'],
                 rows[0]['turn'], now.isoformat(), now.isoformat()),
            ).lastrowid)
        self.db.commit()
        calls = []
        covered = self.proposal(rows[0], matches=['meeting-actions'], decision='skip')
        covered.update(source_ids=ids, reason='The current instruction already preserves the owner label.')
        novel = self.proposal(rows[0], matches=['meeting-actions'], old_text=body,
                              new_text=body + '\nInclude the due date for each action.')
        novel.update(source_ids=ids, rule='Include the due date for each action.')

        def run_model(prompt, output, model, **kwargs):
            proposal = covered if not calls else novel
            self.assertIn('repeated_lesson', prompt)
            details = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])[0]
            current = details['catalog'][0]['skills'][0]
            self.assertIn(body, current['excerpt'])
            self.assertTrue(current['complete'])
            self.assertNotIn('fixture-private-password', current['excerpt'])
            return self.fake_model(proposal, calls)(prompt, output, model, **kwargs)

        def update(*_args):
            self.fail('Repeated lessons must use the stock Reflect path')

        stale_creation = {'name': 'meeting-actions', 'id': 'old-creation', 'kind': 'new', 'status': 'staged'}
        with (patch('scripts.learning.staged_candidates', return_value=[stale_creation]),
              patch('scripts.runtime.run_model', side_effect=run_model),
              patch('scripts.learning_worker.approved_runner', return_value=nullcontext())):
            with patch('scripts.learning_batch._plan', return_value=[]):
                run_batch(self.config, self.db, update=update, now=now)
            outcomes = [run_batch(self.config, self.db, after_turn_id=queue, update=update, now=now)
                        for queue in queues]
        first, second = [batch['items'][0]['result'] for batch in outcomes]
        self.assertEqual('nothing_to_save', first['status'])
        self.assertIsNone(first['candidate']['candidate_id'])
        self.assertEqual('awaiting_review', second['status'])
        self.assertTrue(second['candidate']['candidate_id'])
        self.assertIn('without explicit owner teaching', second['candidate']['reason'])
        self.assertEqual(2, len(calls))
        self.assertEqual(4, self.db.execute('SELECT count(*) FROM learning_lessons').fetchone()[0])
        self.assertEqual(2, self.db.execute("SELECT count(*) FROM after_turn_queue WHERE status='done'").fetchone()[0])
        self.assertNotIn('due date', markdown.read_text(encoding='utf-8'))

    def test_repeated_resource_change_needs_an_explicit_edit_to_the_exact_path(self):
        row = self.add_turn(excerpt='Remember: For future sessions, always update scripts/read.py to preserve dates.')
        lesson = {'repeated_lesson_id': 'seed', 'script_changes': ['scripts/write.py'],
                  'repeated_resource_creations': []}
        self.assertIn('does not explicitly authorize the operation',
                      learning_reflection.repeated_change_review_reason(lesson, [row]))
        lesson['script_changes'] = ['scripts/read.py']
        self.assertIsNone(learning_reflection.repeated_change_review_reason(lesson, [row]))
        for action in ('read', 'leave'):
            mention = dict(row, excerpt=f'Remember: For future sessions, always {action} scripts/read.py unchanged.')
            self.assertIn('does not explicitly authorize the operation',
                          learning_reflection.repeated_change_review_reason(lesson, [mention]))
        creation = dict(row, excerpt='Remember: For future sessions, always create scripts/read.py to preserve dates.')
        self.assertIsNotNone(learning_reflection.repeated_change_review_reason(lesson, [creation]))
        lesson['repeated_resource_creations'] = ['scripts/read.py']
        self.assertIsNotNone(learning_reflection.repeated_change_review_reason(lesson, [row]))
        self.assertIsNone(learning_reflection.repeated_change_review_reason(lesson, [creation]))

    def test_repeated_catalog_omits_body_for_ambiguous_or_stale_binding(self):
        package = self.root / '.agents' / 'skills' / 'meeting-actions'
        other = self.home / '.agents' / 'skills' / 'meeting-actions'
        text = '---\nname: meeting-actions\ndescription: Prepare meeting action lists.\n---\n\n'
        package.mkdir(parents=True)
        other.mkdir(parents=True)
        (package / 'SKILL.md').write_text(text + 'Prepare the action list.\n', encoding='utf-8')
        duplicate = other / 'SKILL.md'
        duplicate.write_text(text + 'This body belongs to a different copy.\n', encoding='utf-8')
        self.config['skills']['meeting-actions'] = {'source': str(package.relative_to(self.root))}
        bound = {'meeting-actions': tree_hash(package)}
        seed = {'rule': 'Preserve action owners.', 'applies_when': 'Preparing a meeting action list.'}
        catalog, _, _ = learning_reflection._catalog(
            self.config, bound, [{'request': 'Prepare the meeting action list.'}], repeated_lesson=seed)
        self.assertTrue(catalog['meeting-actions']['ambiguous'])
        self.assertTrue(all(not entry['excerpt'] for entry in catalog['meeting-actions']['skills']))
        duplicate.unlink()
        (package / 'SKILL.md').write_text(text + 'Prepare the revised action list.\n', encoding='utf-8')
        catalog, _, _ = learning_reflection._catalog(
            self.config, bound, [{'request': 'Prepare the meeting action list.'}], repeated_lesson=seed)
        self.assertFalse(catalog['meeting-actions']['ambiguous'])
        self.assertFalse(catalog['meeting-actions']['skills'][0]['excerpt'])

    def test_incomplete_home_catalog_cannot_make_a_project_target_unique(self):
        project = self.root / '.agents/skills/report-owners'
        personal = self.home / '.hermes/skills/report-owners'
        project.mkdir(parents=True)
        name = project.name
        text = '---\nname: report-owners\ndescription: Report owners.\n---\nKeep the last owner.\n'
        (project / 'SKILL.md').write_text(text)
        self.config['skills'][name] = {'source': str(project.relative_to(self.root))}
        version = tree_hash(project)

        def check(unique, *, incomplete=False):
            receipts = {}
            catalog, targets, partial = learning_reflection._catalog(
                self.config, {name: version}, [], tasks=True, source_receipts=receipts)
            self.assertEqual(incomplete, partial)
            self.assertEqual(not unique, catalog[name]['ambiguous'])
            self.assertEqual(unique, catalog[name]['editable'])
            self.assertEqual(unique, any(item['excerpt'] for item in catalog[name]['skills']))
            self.assertEqual({name: (project, version)} if unique else {}, targets)
            self.assertEqual(targets, receipts)

        check(True)  # Absent optional root.
        personal.mkdir(parents=True)
        (personal / 'SKILL.md').write_text(text)
        check(False)
        iterdir = Path.iterdir

        def unavailable(path):
            if path == personal.parent:
                raise OSError('temporary catalog error')
            return iterdir(path)

        with patch.object(Path, 'iterdir', unavailable):
            check(False, incomplete=True)
        check(False)
        other = personal.rename(personal.with_name('other-skill'))
        (other / 'SKILL.md').write_text(text.replace(name, other.name))
        check(True)

    def test_unverified_leaf_does_not_hide_unrelated_targets(self):
        from scripts import learning_selection

        for name in ('report-owners', 'report-balances'):
            source = self.root / '.agents/skills' / name
            source.mkdir(parents=True)
            (source / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: Report.\n---\nShow the result.\n')
            self.config['skills'][name] = {'source': str(source.relative_to(self.root))}
        other = self.home / '.agents/skills/report-owners'
        other.mkdir(parents=True)
        (other / 'SKILL.md').write_text('Personal guidance.\n')
        mode = learning_selection._mode

        def unavailable(path, **kwargs):
            if path == other / 'SKILL.md':
                raise OSError('temporary lookup error')
            return mode(path, **kwargs)

        reserved = set()
        with patch.object(learning_selection, '_mode', unavailable):
            catalog, targets, partial = learning_reflection._catalog(self.config, {}, [], reserved_names=reserved)
        self.assertEqual({'report-owners'}, reserved)
        self.assertTrue(catalog['report-owners']['ambiguous'])
        self.assertFalse(catalog['report-owners']['editable'])
        self.assertEqual({'report-balances'}, set(targets))
        self.assertFalse(partial)

    def approve_holdout(self, filename, cases):
        dataset = self.root / filename
        dataset.write_text(json.dumps({"evals": cases}), encoding="utf-8")
        return {"path": filename, "sha256": sha256(dataset.read_bytes()).hexdigest()}

    def test_old_profileless_history_does_not_displace_current_evidence(self):
        self.config["excluded_skills"] = ["other-skill"]
        private = "Archived requests used the teal owner column."
        for index in range(learning_reflection.MAX_TURNS):
            row = self.historical_turn(index=index, excerpt=f"{private} Example {index}.")
            details = {**json.loads(row["details"]), "history_bindings": ["visible"]}
            self.db.execute("UPDATE observations SET details=? WHERE id=?", (json.dumps(details), row["id"]))
        archived = self.db.execute("SELECT * FROM observations ORDER BY id").fetchall()
        allowed = self.add_turn(index=len(archived))
        planned = learning_reflection.plan(self.db, self.config, existing=[])
        with self.subTest(path="scheduled"):
            self.assertEqual([[allowed["id"]]], [[r["id"] for r in item["rows"]] for item in planned])

        # An interrupted batch can already contain the old and new rows.
        calls = []
        with (patch("scripts.runtime.require_model_consent"),
              patch("scripts.runtime.run_model", side_effect=self.fake_model(self.proposal(allowed), calls)),
              patch("scripts.learning_worker.approved_runner", return_value=nullcontext())):
            result = learning_reflection.reflect(self.config, self.db, allowed["topic"],
                                                 [*archived, allowed], 17, "item-1")
        self.assertEqual(result["status"], "awaiting_checks", result)
        self.assertEqual(len(calls), 1)
        self.assertIn(allowed["excerpt"], calls[0][0])
        self.assertNotIn(private, calls[0][0])
        saved = self.db.execute("SELECT source_rows FROM learning_lessons").fetchone()[0]
        self.assertEqual(json.loads(saved), [allowed["id"]])

    def test_approved_holdout_is_removed_before_model_and_does_not_use_slots(self):
        private = "Format the independent blue meeting notes."
        other = "Summarize the approved automation-only notes."
        self.config["approval"] = {"meeting-actions": {"datasets": {"holdout": self.approve_holdout(
            "per-skill.json", [{"id": "protected-id", "prompt": private, "group": "family-3"}],
        )}}}
        self.config["automation_inputs"] = {"cases": {"another-topic": {"holdout": self.approve_holdout(
            "scheduled.json", [{"id": "second-id", "prompt": other}],
        )}}}
        by_prompt = self.add_turn(index=1, prompt=f"Extra instructions. {private}", excerpt="Private prompt rule.")
        by_id = self.add_turn(index=2, excerpt="Private ID rule. [skillcraft-case:protected-id]")
        by_group = self.add_turn(index=3, excerpt="Private group rule.")
        by_batch = self.add_turn(index=4, prompt=other, excerpt="Private automation rule.")
        allowed = self.add_turn(index=5)
        planned = learning_reflection.plan(self.db, self.config, existing=[])
        self.assertEqual([[allowed["id"]]], [[row["id"] for row in item["rows"]] for item in planned])

        calls = []
        with (patch("scripts.runtime.require_model_consent"),
              patch("scripts.runtime.run_model", side_effect=self.fake_model(self.proposal(allowed), calls)),
              patch("scripts.learning_worker.approved_runner", return_value=nullcontext())):
            result = learning_reflection.reflect(self.config, self.db, allowed["topic"],
                                                 [by_prompt, by_id, by_group, by_batch, allowed], 17, "item-1")
        self.assertEqual("awaiting_checks", result["status"])
        self.assertEqual(1, len(calls))
        self.assertIn(allowed["excerpt"], calls[0][0])
        for phrase in (private, other, by_id["excerpt"], by_group["excerpt"]):
            self.assertNotIn(phrase, calls[0][0])
        sources = self.db.execute("SELECT source_rows FROM learning_lessons").fetchone()[0]
        self.assertEqual([allowed["id"]], json.loads(sources))

    def test_stale_approved_holdout_blocks_model_before_evidence_is_read(self):
        approval = self.approve_holdout("holdout.json", [{"id": "heldout", "prompt": "Previous version."}])
        self.config["approval"] = {"meeting-actions": {"datasets": {"holdout": approval}}}
        self.approve_holdout("holdout.json", [{"id": "heldout", "prompt": "Changed after approval."}])
        row = self.add_turn()
        calls = []
        result = self.reflect_with_model(row, self.proposal(row), calls)
        self.assertEqual("reflection_preflight_error", result["status"])
        self.assertEqual([], calls)

    def test_codex_preflight_distinguishes_missing_authorization(self):
        row = self.add_turn()
        for batch, env, expected in (
            (17, {}, "authorization_required"),
            (18, {"SKILLCRAFT_CODEX_HOME": str(self.home)}, "authorization_required"),
            (19, {"CODEX_API_KEY": "synthetic-placeholder"}, "reflection_preflight_error"),
        ):
            with (self.subTest(batch=batch),
                patch.dict(os.environ, {
                    "HOME": str(self.home), "PATH": os.environ.get("PATH", ""),
                    "SKILLCRAFT_TEMP": str(self.state), "TMPDIR": str(self.state),
                    "SKILLCRAFT_CODEX": str(self.root / "no-codex-binary"), **env,
                }, clear=True),
                patch("scripts.runtime.require_model_consent"),
                patch("scripts.learning_worker.approved_runner", return_value=nullcontext()),
            ):
                result = learning_reflection.reflect(self.config, self.db, row["topic"], [row], batch, "item-1")
                run_file = self.state / "batches" / str(batch) / "item-1" / "reflector" / "run.json"
                run = json.loads(run_file.read_text())
                self.assertEqual(run["status"], "preflight_error")
                self.assertEqual(result["status"], expected)
                self.assertNotIn(run["error"], json.dumps(result))
                self.assertEqual('not_sent', result['model_failure']['dispatch'])
                self.assertEqual('none', result['model_failure']['provider_charge'])
                self.assertEqual('authorization_required' if batch != 19 else 'preflight_error',
                                 result['model_failure']['category'])

    def test_reapproved_holdout_does_not_reenter_reflection_via_a_prior_lesson(self):
        earlier = self.add_turn(index=1, prompt="Build the proprietary fixture with independent blue notes.")
        proposal = self.proposal(earlier, decision="skip")
        proposal["rule"] = "Unique old fixture rule."
        self.reflect_with_model(earlier, proposal, [])
        self.config["approval"] = {"meeting-actions": {"datasets": {"holdout": self.approve_holdout(
            "holdout.json", [{"id": "new-holdout", "prompt": json.loads(earlier["details"])["prompt"]}],
        )}}}
        allowed = self.add_turn(index=2)
        calls = []
        result = self.reflect_with_model(allowed, self.proposal(allowed), calls, batch_id=18)
        self.assertEqual("awaiting_checks", result["status"])
        self.assertNotIn(proposal["rule"], calls[0][0])

    def test_uncited_historical_context_taints_lesson_and_survives_restart_before_ab(self):
        historical = self.historical_turn(
            index=1, excerpt="Remember this rule: For future chats, always preserve the [redacted] value.",
        )
        self.assertTrue(learning_reflection.historical_rule(historical["excerpt"]))
        live = self.add_turn(index=2)
        proposal = self.proposal(live)
        proposal["rule"] = "A model-only lesson based on mixed historical context."
        self.config["automation"].update({"auto_apply": True, "ab_before_apply": True})
        calls = []

        with (patch("scripts.runtime.require_model_consent"),
              patch("scripts.runtime.run_model", side_effect=self.fake_model(proposal, calls)),
              patch("scripts.learning_worker.approved_runner", return_value=nullcontext())):
            result = learning_reflection.reflect(self.config, self.db, live["topic"],
                                                 [historical, live], 17, "item-1")

        self.assertEqual("awaiting_checks", result["status"])
        self.assertEqual([live["id"]], result["source_ids"], "the model cites only the live turn")
        self.assertTrue(result["historical_context_review_only"])
        self.assertEqual([historical["id"]], result["review_only_historical_source_ids"])
        self.assertTrue(calls[0][3]["text_only"])
        candidate, _ = load_candidate(candidate_id=result["candidate_id"], state_dir=self.state)
        self.assertTrue(candidate["lesson"]["historical_context_review_only"])

        # A later worker process must still refuse both A/B and automatic publish.
        self.db.commit()
        self.db.close()
        self.db = sqlite3.connect(self.journal)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        with patch("scripts.learning_batch.create_candidate",
                   side_effect=AssertionError("historical context must block starting A/B")):
            evaluated = learning_reflection.evaluate(
                self.config, self.db, result["lesson_id"], {}, [historical, live], 18,
            )
        self.assertEqual("awaiting_review", evaluated["status"])
        self.assertIn("Historical context influenced", evaluated["reason"])
        self.assertEqual([], learning_reflection.plan(self.db, self.config, existing=[]))

    def test_context_derived_prior_lesson_is_not_optimizer_input_for_later_live_draft(self):
        historical = self.historical_turn(index=1)
        live = self.add_turn(index=2)
        prior = self.proposal(live)
        prior["decision"] = "skip"
        prior["rule"] = "Do not repeat the historical session-specific preference."
        calls = []
        with (patch("scripts.runtime.require_model_consent"),
              patch("scripts.runtime.run_model", side_effect=self.fake_model(prior, calls)),
              patch("scripts.learning_worker.approved_runner", return_value=nullcontext())):
            first = learning_reflection.reflect(self.config, self.db, live["topic"],
                                                [historical, live], 17, "item-1")
        self.assertTrue(first["historical_context_review_only"])

        later = self.add_turn(index=3)
        calls = []
        result = self.reflect_with_model(later, self.proposal(later), calls, batch_id=18)
        self.assertEqual("awaiting_checks", result["status"])
        self.assertNotIn(prior["rule"], calls[0][0])
        self.assertFalse(result["historical_context_review_only"])

    def test_prior_summary_with_transitive_archived_lineage_is_not_optimizer_input(self):
        from scripts.learning_history import _store_observations, history_observations

        live = self.add_turn(index=1)
        topic = live['topic']
        healthy = {'rule': 'Previously approved owner formatting note.', 'applies_when': 'During action lists.'}
        learning_reflection._persist(self.db, 'healthy', topic, [live], healthy)
        rule = 'Remember: For future sessions, always preserve the owner label in meeting action lists.'
        source = {'session': 'native', 'turns': [{'id': 'teaching', 'user': rule, 'assistant': 'Understood.'}]}
        imported, _ = history_observations([source], ['teaching'])
        _store_observations(self.db, imported)
        archived = self.db.execute('SELECT * FROM observations WHERE session=?', ('native',)).fetchone()
        learning_reflection._persist(self.db, 'archive', topic, [archived],
                                     {'rule': rule, 'applies_when': 'During action lists.'})
        inherited = {'rule': 'A legacy summary derived from an archived teaching.',
                     'applies_when': 'During action lists.'}
        learning_reflection._persist(self.db, 'inherited', topic, [live], inherited)
        self.db.commit()

        later = self.add_turn(index=2)
        calls = []
        result = self.reflect_with_model(later, self.proposal(later), calls)
        self.assertEqual('awaiting_checks', result['status'])
        self.assertNotIn(rule, calls[0][0])
        self.assertNotIn(inherited['rule'], calls[0][0])
        self.assertIn(healthy['rule'], calls[0][0])
        self.assertTrue(result['archived_prior_lineage_checked'])

        # A candidate saved by an older Reflect build has no proof that its
        # optimizer prompt excluded the archive. Block it before any A/B.
        legacy = dict(result)
        del legacy['archived_prior_lineage_checked']
        self.db.execute('UPDATE learning_lessons SET lesson=? WHERE id=?',
                        (json.dumps(legacy), result['lesson_id']))
        self.db.commit()
        self.config['automation'].update(ab_before_apply=True, auto_apply=True)
        with patch('scripts.learning_batch.create_candidate', side_effect=AssertionError('Legacy A/B started')):
            evaluated = learning_reflection.evaluate(self.config, self.db, result['lesson_id'], {}, [later], 18)
        self.assertEqual('awaiting_review', evaluated['status'])
        self.assertIn('re-reflect', evaluated['reason'])

    def test_one_correction_without_case_stages_text_draft_and_duplicate_reuses_it(self):
        row = self.add_turn()
        calls = []
        result = self.reflect_with_model(row, self.proposal(row), calls)

        self.assertEqual("awaiting_checks", result["status"])
        self.assertTrue(result["candidate_id"].startswith("lesson-"))
        self.assertEqual(1, len(calls))
        candidate, path = load_candidate(candidate_id=result["candidate_id"], state_dir=self.state)
        self.assertEqual("new", candidate["kind"])
        self.assertEqual("staged", candidate["status"])
        self.assertEqual("meeting-actions", candidate["name"])
        self.assertIsNone(candidate["verification"])
        self.assertIn("Preserve each owner label", (path / "SKILL.md").read_text())
        self.assertIsNone(candidate.get("case_id"))

        self.db.commit()
        self.db.close()
        self.db = sqlite3.connect(self.journal)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        duplicate = learning_reflection.reflect(self.config, self.db, row["topic"], [row], 18, "item-1")
        self.assertEqual("already_reflected", duplicate["status"])
        self.assertEqual(result["candidate_id"], duplicate["candidate_id"])
        self.assertEqual(1, len(calls), "duplicate reflection must not spend another model run")
        self.assertEqual([], learning_reflection.plan(self.db, self.config, existing=[]))

    def test_existing_bound_skill_is_patched_and_later_ab_uses_same_staged_id(self):
        source = self.root / ".agents/skills/meeting-actions"
        source.mkdir(parents=True)
        original = (
            "---\nname: meeting-actions\ndescription: Create a meeting action list.\n---\n"
            "# Rules\n\nKeep the owner label.\nKeep the due date.\n"
        )
        (source / "SKILL.md").write_text(original, encoding="utf-8")
        version = tree_hash(source)
        self.config["skills"] = {"meeting-actions": {"source": ".agents/skills/meeting-actions"}}
        row = self.add_turn(skill="meeting-actions", version=version)
        proposal = self.proposal(row, matches=["meeting-actions"], old_text="Keep the owner label.",
                                 new_text="Keep the owner label on every action.")
        calls = []
        result = self.reflect_with_model(row, proposal, calls)
        self.assertEqual("awaiting_checks", result["status"])
        self.assertEqual("meeting-actions", result["name"])
        candidate, path = load_candidate(candidate_id=result["candidate_id"], state_dir=self.state)
        self.assertEqual("revision", candidate["kind"])
        self.assertEqual(str(source), candidate["source_path"])
        self.assertEqual(version, candidate["source_hash"])
        staged_text = (path / "SKILL.md").read_text()
        self.assertIn("Keep the owner label on every action.", staged_text)
        self.assertIn("Keep the due date.", staged_text)

        from scripts.learning_reflection import evaluate
        captured = []
        def create_candidate(config, db, name, settings, rows, batch_id, *, staged_id=None):
            captured.append((name, staged_id))
            return {"status": "awaiting_checks", "staged_id": staged_id}
        lesson_id = result["lesson_id"]
        from scripts import learning_candidates
        with patch("scripts.learning_batch.create_candidate", side_effect=create_candidate), \
             patch("scripts.learning_candidates.check_automatic_draft",
                   wraps=learning_candidates.check_automatic_draft) as preflight:
            evaluated = evaluate(self.config, self.db, lesson_id, {}, [row], 19)
        self.assertEqual("awaiting_checks", evaluated["status"])
        self.assertEqual([("meeting-actions", result["candidate_id"])], captured)
        self.assertIsNone(preflight.call_args.kwargs["enrolled_source"])
        lesson = json.loads(self.db.execute(
            "SELECT lesson FROM learning_lessons WHERE id=?", (lesson_id,)
        ).fetchone()["lesson"])
        self.assertEqual("awaiting_checks", lesson["verification_status"])

    def make_script_skill(self, *, editable=None):
        source = self.root / ".agents/skills/meeting-actions"
        (source / "scripts").mkdir(parents=True)
        (source / "SKILL.md").write_text(
            "---\nname: meeting-actions\ndescription: Create a meeting action list.\n---\n# Rules\n",
            encoding="utf-8",
        )
        (source / "scripts/format.py").write_text("def format_owner(owner):\n    return owner\n", encoding="utf-8")
        (source / "README.txt").write_text("Keep this support file.\n", encoding="utf-8")
        version = tree_hash(source)
        self.config["skills"] = {"meeting-actions": {
            "source": ".agents/skills/meeting-actions",
            "editable": editable or ["SKILL.md", "scripts/*"],
        }}
        row = self.add_turn(skill="meeting-actions", version=version)
        return source, version, row

    def test_reflect_stages_explicit_script_change_as_full_tree_and_disables_tools(self):
        source, version, row = self.make_script_skill()
        replacement = "def format_owner(owner):\n    return owner.strip()\n"
        proposal = self.proposal(row, matches=["meeting-actions"], script_changes=[
            {"path": "scripts/format.py", "content": replacement},
        ])
        calls = []
        result = self.reflect_with_model(row, proposal, calls)

        self.assertEqual("awaiting_checks", result["status"])
        self.assertEqual(version, tree_hash(source))
        self.assertIn('"path": "scripts/format.py"', calls[0][0])
        self.assertTrue(calls[0][3]["text_only"])
        self.assertIn("script_changes", calls[0][3]["output_schema"]["required"])
        candidate, snapshot = load_candidate(candidate_id=result["candidate_id"], state_dir=self.state)
        self.assertEqual("revision", candidate["kind"])
        self.assertTrue(candidate["requires_manual_apply"])
        self.assertEqual(replacement, (snapshot / "scripts/format.py").read_text())
        self.assertEqual("Keep this support file.\n", (snapshot / "README.txt").read_text())
        self.assertEqual("# Rules\n", (snapshot / "SKILL.md").read_text().split("---\n", 2)[-1])

    def test_reflect_stages_reference_edit_with_exact_safe_skill_link(self):
        source = self.root / ".agents/skills/meeting-actions"
        (source / "references").mkdir(parents=True)
        skill = "---\nname: meeting-actions\ndescription: Create a meeting action list.\n---\n# Rules\n"
        (source / "SKILL.md").write_text(skill, encoding="utf-8")
        (source / "references/owners.md").write_text("# Owners\nKeep labels.\n", encoding="utf-8")
        version = tree_hash(source)
        self.config["skills"] = {"meeting-actions": {
            "source": ".agents/skills/meeting-actions",
            "editable": ["SKILL.md", "*/owners.md"],
        }}
        row = self.add_turn(skill="meeting-actions", version=version)
        path = "references/owners.md"
        content = "# Owners\nPreserve each owner label.\n"
        proposal = self.proposal(row, matches=["meeting-actions"], old_text="# Rules",
                                 new_text=f"# Rules\n\n- [Owner rules]({path})",
                                 reference_changes=[{"path": path, "content": content}])
        calls = []
        result = self.reflect_with_model(row, proposal, calls)

        self.assertEqual("awaiting_checks", result["status"], result.get("reason"))
        self.assertTrue(calls[0][3]["text_only"])
        self.assertIn("reference_changes", calls[0][3]["output_schema"]["required"])
        self.assertIn('Permitted reference path patterns: ["*/owners.md"]', calls[0][0])
        self.assertEqual(version, tree_hash(source))
        candidate, snapshot = load_candidate(candidate_id=result["candidate_id"], state_dir=self.state)
        self.assertTrue(candidate["requires_manual_apply"])
        self.assertEqual(content, (snapshot / path).read_text())
        self.assertIn(f"]({path})", (snapshot / "SKILL.md").read_text())

    def test_reflect_keeps_holdout_file_copies_out_of_editable_context(self):
        from scripts.learning_automation import automation_approval

        source = self.root / ".agents/skills/meeting-actions"
        (source / "references").mkdir(parents=True)
        (source / "scripts").mkdir()
        (source / "SKILL.md").write_text(
            "---\nname: meeting-actions\ndescription: Create a meeting action list.\n---\n# Rules\n")
        (source / "references/public.md").write_text("Plain approved operating notes.\n")
        held = ["SC_HELDOUT_ALPHA", "SC_HELDOUT_ALPHA", "SC_HELDOUT_BETA"]
        fixture = json.dumps({"schedule": held})
        (source / "scripts/copied.py").write_text(fixture)
        (source / "references/reformatted.txt").write_text(
            "\ufeff" + json.dumps({"other": list(reversed(held))}, indent=2))
        (source / "references/projected.txt").write_text(json.dumps(
            {"other": [{"case": "SC_HELDOUT_PROJECTED", "repeat": 2, "arm": "B", "metadata": "extra"}]},
            indent=2))
        (source / "references/other.txt").write_text(json.dumps({"other": ["x", "x", "y"]}))
        (self.root / "evals").mkdir()
        (self.root / "evals/fixture.json").write_text(fixture)
        (self.root / "evals/projected.json").write_text(
            json.dumps({"schedule": [["SC_HELDOUT_PROJECTED", 2, "B"]]}))
        train = {"id": "train", "prompt": "Process a training report."}
        heldout = {"id": "holdout", "prompt": "Process a separate protected report.",
                   "files": ["evals/fixture.json", "evals/projected.json"],
                   "checks": [{"type": "json_multiset_matches_input", "text": "Preserve the schedule.",
                               "file": "report.json", "input": {"file": "fixture.json", "path": ["schedule"]}},
                              {"type": "json_multiset_matches_input", "text": "Preserve the projected schedule.",
                               "file": "projected-report.json", "row_fields": ["case", "repeat", "arm"],
                               "input": {"file": "projected.json", "path": ["schedule"]}}]}
        (self.root / "evals/train.json").write_text(json.dumps([train]))
        (self.root / "evals/holdout.json").write_text(json.dumps([heldout]))
        self.config["automation"]["cases"] = {"meeting-actions": {"train": "evals/train.json",
                                                                  "holdout": "evals/holdout.json"}}
        self.config["automation_inputs"] = automation_approval(self.config)
        self.config["skills"] = {"meeting-actions": {"source": ".agents/skills/meeting-actions",
                                                    "editable": ["SKILL.md", "references/*", "scripts/*"]}}
        row = self.add_turn(skill="meeting-actions", version=tree_hash(source))
        calls = []
        self.reflect_with_model(row, self.proposal(row, matches=["meeting-actions"], decision="skip"), calls)
        prompt = calls[0][0]
        self.assertIn("Plain approved operating notes.", prompt)
        self.assertIn("references/other.txt", prompt)
        self.assertNotIn("SC_HELDOUT_ALPHA", prompt)
        self.assertNotIn("SC_HELDOUT_PROJECTED", prompt)
        self.assertNotIn("scripts/copied.py", prompt)
        self.assertNotIn("references/reformatted.txt", prompt)
        for validate, target in (
            (learning_reflection._validate_script_changes, "scripts/copied.py"),
            (learning_reflection._validate_reference_changes, "references/reformatted.txt"),
            (learning_reflection._validate_reference_changes, "references/projected.txt"),
        ):
            with self.assertRaisesRegex(ValueError, "protected holdout"):
                validate(self.config, "meeting-actions", source, tree_hash(source),
                         [{"path": target, "content": "Replace the hidden example.\n"}])

    def test_reflect_catalog_omits_approved_skill_text(self):
        from scripts.learning_automation import automation_approval

        source = self.root / ".agents/skills/meeting-actions"
        source.mkdir(parents=True)
        private = "---\nname: meeting-actions\ndescription: SC_CATALOG_PRIVATE\n---\nPrivate evaluation answer.\n"
        (source / "SKILL.md").write_text(private)
        visible = self.root / ".agents/skills/public-notes"
        visible.mkdir()
        (visible / "SKILL.md").write_text("---\nname: public-notes\ndescription: Visible operating notes.\n---\n")
        train = {"id": "train", "prompt": "Process a training report."}
        heldout = {"id": "protected", "prompt": "Process an independent protected report.",
                   "files": [".agents/skills/meeting-actions/SKILL.md"]}
        (self.root / "train.json").write_text(json.dumps([train]))
        (self.root / "holdout.json").write_text(json.dumps([heldout]))
        self.config["automation"]["cases"] = {"meeting-actions": {"train": "train.json", "holdout": "holdout.json"}}
        self.config["automation_inputs"] = automation_approval(self.config)
        self.config["skills"] = {"meeting-actions": {"source": ".agents/skills/meeting-actions",
                                                    "editable": ["SKILL.md", "references/*"]}}
        row = self.add_turn(skill="meeting-actions", version=tree_hash(source))
        calls = []
        self.reflect_with_model(row, self.proposal(row, matches=["meeting-actions"], decision="skip"), calls)
        prompt = calls[0][0]
        self.assertIn("Visible operating notes.", prompt)
        self.assertNotIn("SC_CATALOG_PRIVATE", prompt)
        self.assertNotIn("Private evaluation answer.", prompt)
        self.assertIn('"name": "meeting-actions", "skills": [{"description": "", "excerpt": ""}], '
                      '"ambiguous": false, "editable": false', prompt)

    def test_linked_catalog_checks_the_owning_scope(self):
        from scripts.learning_automation import automation_approval

        owner_root = self.root / "linked-owner"
        source = owner_root / ".agents/skills/owner-notes"
        source.mkdir(parents=True)
        path = source / "SKILL.md"
        path.write_text("---\nname: owner-notes\ndescription: Owner notes canary.\n---\nProtected owner content.\n")
        local_link = self.root / ".agents/skills/owner-notes"
        local_link.parent.mkdir(parents=True)
        local_link.symlink_to(source, target_is_directory=True)
        self.config["linked_skill_roots"] = (owner_root,)
        self.config["skills"] = {"owner-notes": {"source": ".agents/skills/owner-notes", "linked_target": str(source)}}
        owner = {"root": owner_root, "scope": "project", "approval": {},
                 "skills": {"owner-notes": {"source": ".agents/skills/owner-notes"}},
                 "automation": {"harnesses": {}, "cases": {"owner-notes": {"train": "train.json",
                                                                          "holdout": "holdout.json"}}}}
        (owner_root / "train.json").write_text(json.dumps([{"id": "train", "prompt": "Ordinary notes."}]))
        (owner_root / "holdout.json").write_text(json.dumps([
            {"id": "secret", "prompt": "Owner-protected task.", "files": [".agents/skills/owner-notes/SKILL.md"]}]))
        owner["automation_inputs"] = automation_approval(owner)
        bound = {"owner-notes": tree_hash(source)}
        with patch("scripts.learning.config_for", return_value=owner) as resolve:
            catalog, targets, _ = learning_reflection._catalog(self.config, bound, [])
        resolve.assert_called_once_with(source, trusted_internal=True)
        self.assertEqual(catalog["owner-notes"]["skills"], [{"description": "", "excerpt": ""}])
        self.assertEqual(targets, {})
        for incomplete in ({**owner, "automation_inputs": None, "automation_needs_approval": True},
                           {**owner, "automation_inputs": {"cases": {}, "binary": None}}):
            with patch("scripts.learning.config_for", return_value=incomplete):
                catalog, _, _ = learning_reflection._catalog(self.config, bound, [])
            self.assertEqual(catalog["owner-notes"]["skills"], [{"description": "", "excerpt": ""}])
        visible = {**owner, "automation": {**owner["automation"], "cases": {}},
                   "automation_inputs": {"cases": {}, "binary": None}}
        with patch("scripts.learning.config_for", return_value=visible):
            catalog, _, _ = learning_reflection._catalog(self.config, bound, [])
        self.assertIn("Protected owner content.", catalog["owner-notes"]["skills"][0]["excerpt"])

    def test_generated_description_round_trips_before_staging_once(self):
        body = "\n# Receipts\r\n\r\nReceived: 5 units.\n---\n#123\n"
        description = 'Format incoming stock with Received: followed by the quantity and unit.'
        header = "---\nname: inventory-receipts\ndescription: "
        for index, (expected, fields) in enumerate((
                (description, {"skill_md": header + description + "\n---\n" + body}),
                (description, {"skill_md": header + json.dumps(description) + "\n---\n" + body}),
                ("Stock: two\nTotal: three", {"skill_md": header + "|-\n  Stock: two\n  Total: three\n---\n" + body}),
                ('Поступило: "пять" #123 📦\nЕдиниц: 5.\n', {"description": 'Поступило: "пять" #123 📦\nЕдиниц: 5.\n',
                                                       "skill_md": body})), 1):
            with self.subTest(index=index):
                name = "inventory-receipts" if index == 1 else f"inventory-receipts-{index}"
                row = self.add_turn(index=index, topic=name)
                proposal = {**self.proposal(row, name=name), **fields}
                proposal["skill_md"] = proposal["skill_md"].replace("name: inventory-receipts", "name: " + name)
                calls = []
                first = self.reflect_with_model(row, proposal, calls, batch_id=index)
                self.assertEqual(first["status"], "awaiting_checks", first.get("reason"))
                record, draft = load_candidate(state_dir=self.state, candidate_id=first["candidate_id"])
                text = (draft / "SKILL.md").read_bytes().decode("utf-8")
                metadata, saved_body = parse_frontmatter(text, required=True)
                self.assertEqual((metadata["name"], metadata["description"]), (name, expected))
                self.assertEqual(metadata["metadata"]["provenance"], "skillcraft")
                self.assertEqual(saved_body, body)
                self.assertEqual(tree_hash(draft), record["candidate_hash"])
                again = self.reflect_with_model(row, proposal, calls, batch_id=index + 10)
                self.assertEqual(again["status"], "already_reflected")
                self.assertEqual(again["candidate_id"], first["candidate_id"])
                (prompt, output, _, kwargs), = calls
                self.assertIn("description", kwargs["output_schema"]["required"])
                self.assertIn("Markdown body", prompt)
                self.assertEqual(json.loads((output / "response.txt").read_text()), proposal)

    def test_ambiguous_generated_metadata_stays_in_review(self):
        header = "---\nname: meeting-actions\ndescription: "
        body = "\n---\nPreserve the owner.\n"
        for index, fields in enumerate((
                {"skill_md": header + "Format totals #123: units." + body},
                {"skill_md": header + "Format incoming\n  stock #123" + body},
                {"skill_md": header + "|\n  Format totals.\n  Keep each unit." + body},
                {"skill_md": header + ">\n  Format totals.\n  Keep each unit." + body},
                {"skill_md": header + "Format: totals.\ndescription: Duplicate." + body},
                {"skill_md": header + "First.\ndescription: Second." + body},
                {"skill_md": header + '"Open: quote' + body},
                {"skill_md": header + "Format: totals.\n  notes: extra" + body},
                {"skill_md": header + "Valid." + body, "description": "Different."},
                {"skill_md": "---\nnull" + body},
                {"skill_md": "Body.", "description": "x" * 1025},
                {"skill_md": "Body.", "description": ["not a string"]},
                {"skill_md": "Body.", "description": "  "},
                {"skill_md": "", "description": "Valid."}), 1):
            with self.subTest(index=index):
                name = f"meeting-actions-{index}"
                row = self.add_turn(index=index, topic=name)
                calls = []
                proposal = {**self.proposal(row, name=name), **fields}
                proposal["skill_md"] = proposal["skill_md"].replace("name: meeting-actions", "name: " + name)
                result = self.reflect_with_model(row, proposal, calls, batch_id=index)
                self.assertEqual(result["status"], "needs_review", result.get("reason"))
                self.assertTrue(result["reason"])
                self.assertNotIn("#123", result["reason"])
                self.assertIsNone(result.get("candidate_id"))
                self.assertEqual(len(calls), 1)

    def test_generated_description_is_checked_before_yaml_escaping(self):
        row = self.add_turn()
        proposal = {**self.proposal(row), "description": "Internal\nlabel", "skill_md": "Preserve the owner.\n"}
        with patch("scripts.learning.SECRET", re.compile(r"Internal\s+label")):
            with self.assertRaisesRegex(ValueError, "frontmatter"):
                learning_reflection._draft(self.config, "meeting-actions", None, proposal, "private-description", {}, [row])
        self.assertFalse((self.state / "candidates/private-description").exists())

    def test_reflect_rejects_complete_holdout_before_staging_new_skill(self):
        from scripts.learning_automation import automation_approval

        row = self.add_turn()
        proposal = self.proposal(row)
        fixture = self.root / "protected-answer.md"
        fixture.write_text(proposal["skill_md"])
        (self.root / "train.json").write_text(json.dumps([{"id": "train", "prompt": "Ordinary notes."}]))
        (self.root / "holdout.json").write_text(json.dumps([
            {"id": "secret", "prompt": "Protected review task.", "files": [fixture.name]}]))
        self.config["automation"]["cases"] = {"meeting-actions": {"train": "train.json", "holdout": "holdout.json"}}
        self.config["automation_inputs"] = automation_approval(self.config)
        with self.assertRaisesRegex(ValueError, "protected holdout"):
            learning_reflection._draft(self.config, "meeting-actions", None, proposal, "protected-answer", {}, [row])
        self.assertFalse((self.state / "candidates/protected-answer").exists())

        # Formatting the old response must not make a protected copy eligible.
        original = proposal["skill_md"].replace("Create an action list", "Create actions: an action list")
        for field in ("skill_md", "description"):
            with self.subTest(field=field):
                fixture.write_text(original)
                self.config["automation_inputs"] = automation_approval(self.config)
                data = {**proposal, field: original}
                if field == "description":
                    data["skill_md"] = "Create an action list.\n"
                with self.assertRaisesRegex(ValueError, "protected holdout"):
                    learning_reflection._draft(self.config, "meeting-actions", None, data, "protected-answer", {}, [row])
                self.assertFalse((self.state / "candidates/protected-answer").exists())

    def test_strict_ab_reference_only_scope_stages_candidate_for_review(self):
        source = self.root / ".agents/skills/meeting-actions"
        (source / "references").mkdir(parents=True)
        skill = "---\nname: meeting-actions\ndescription: Create a meeting action list.\n---\n# Rules\n\n- [Owner rules](references/owners.md)\n"
        (source / "SKILL.md").write_text(skill, encoding="utf-8")
        (source / "references/owners.md").write_text("# Owners\nKeep labels.\n", encoding="utf-8")
        version = tree_hash(source)
        self.config["skills"] = {"meeting-actions": {
            "source": ".agents/skills/meeting-actions", "editable": ["references/*.md"],
        }}
        self.config["automation"]["ab_before_apply"] = True
        row = self.add_turn(skill="meeting-actions", version=version)
        path = "references/owners.md"
        proposal = self.proposal(row, matches=["meeting-actions"],
                                 reference_changes=[{"path": path, "content": "# Owners\nPreserve labels.\n"}])
        calls = []
        reflected = self.reflect_with_model(row, proposal, calls)
        self.assertEqual("awaiting_checks", reflected["status"], reflected.get("reason"))
        self.assertIn("reference_changes", calls[0][3]["output_schema"]["required"])
        self.assertNotIn("script_changes", calls[0][3]["output_schema"]["properties"])
        _, snapshot = load_candidate(candidate_id=reflected["candidate_id"], state_dir=self.state)
        self.assertEqual(skill, (snapshot / "SKILL.md").read_text())
        self.assertEqual("# Owners\nPreserve labels.\n", (snapshot / path).read_text())
        evaluated = learning_reflection.evaluate(self.config, self.db, reflected["lesson_id"], {}, [row], 19)
        self.assertEqual("awaiting_review", evaluated["status"])
        self.assertIn("strict A/B publication is not supported", evaluated["reason"])

    def test_editable_resource_patterns_can_glob_the_resource_directory(self):
        self.assertEqual(["*/format.py"], learning_reflection._script_patterns(
            {"editable": ["*/format.py"]}))
        self.assertEqual(["**/*.md"], learning_reflection._reference_patterns(
            {"editable": ["**/*.md"]}))

    def test_reflect_skips_oversized_script_and_stages_text_lesson(self):
        source, _version, _row = self.make_script_skill()
        oversized = b"#" + b"x" * 24_000
        (source / "scripts/large.py").write_bytes(oversized)
        row = self.add_turn(index=2, skill="meeting-actions", version=tree_hash(source))
        proposal = self.proposal(row, matches=["meeting-actions"], old_text="# Rules",
                                 new_text="# Rules\n\nPreserve each owner label.", script_changes=[])
        calls = []

        result = self.reflect_with_model(row, proposal, calls)

        self.assertEqual("awaiting_checks", result["status"], result.get("reason"))
        self.assertIn('"path": "scripts/format.py"', calls[0][0])
        self.assertNotIn("scripts/large.py", calls[0][0])
        _candidate, snapshot = load_candidate(candidate_id=result["candidate_id"], state_dir=self.state)
        self.assertIn("Preserve each owner label.", (snapshot / "SKILL.md").read_text())
        self.assertEqual(oversized, (snapshot / "scripts/large.py").read_bytes())

    def test_reflect_rejects_script_path_outside_explicit_editable_patterns(self):
        _source, _version, row = self.make_script_skill(editable=["SKILL.md", "scripts/format.py"])
        proposal = self.proposal(row, matches=["meeting-actions"], script_changes=[
            {"path": "scripts/new.py", "content": "print('new')\n"},
        ])
        result = self.reflect_with_model(row, proposal, [])
        self.assertEqual("needs_review", result["status"])
        self.assertIsNone(result["candidate_id"])

    def test_reflect_can_create_first_script_from_an_explicit_empty_path_pattern(self):
        source = self.root / ".agents/skills/meeting-actions"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text(
            "---\nname: meeting-actions\ndescription: Create a meeting action list.\n---\n# Rules\n",
            encoding="utf-8",
        )
        version = tree_hash(source)
        self.config["skills"] = {"meeting-actions": {
            "source": ".agents/skills/meeting-actions", "editable": ["scripts/format.py"],
        }}
        row = self.add_turn(skill="meeting-actions", version=version)
        content = "def format_owner(owner):\n    return owner.strip()\n"
        calls = []
        result = self.reflect_with_model(row, self.proposal(
            row, matches=["meeting-actions"], script_changes=[
                {"path": "scripts/format.py", "content": content},
            ]), calls)
        self.assertEqual("awaiting_checks", result["status"])
        self.assertIn('Permitted script path patterns: ["scripts/format.py"]', calls[0][0])
        self.assertTrue(calls[0][3]["text_only"])
        _candidate, snapshot = load_candidate(candidate_id=result["candidate_id"], state_dir=self.state)
        self.assertEqual(content, (snapshot / "scripts/format.py").read_text())
        self.assertEqual(version, tree_hash(source))

    def test_reflect_preflight_accepts_script_candidate_in_explicitly_enrolled_nonstandard_root(self):
        source = self.root / "skills/meeting-actions"
        (source / "scripts").mkdir(parents=True)
        (source / "SKILL.md").write_text(
            "---\nname: meeting-actions\ndescription: Create a meeting action list.\n---\n# Rules\n",
            encoding="utf-8",
        )
        (source / "scripts/format.py").write_text("def format_owner(owner):\n    return owner\n", encoding="utf-8")
        version = tree_hash(source)
        self.config["skills"] = {"meeting-actions": {
            "source": "skills/meeting-actions", "editable": ["SKILL.md", "scripts/*"],
        }}
        row = self.add_turn(skill="meeting-actions", version=version)
        result = self.reflect_with_model(row, self.proposal(
            row, matches=["meeting-actions"], script_changes=[
                {"path": "scripts/format.py", "content": "def format_owner(owner):\n    return owner.strip()\n"},
            ]), [])
        self.assertEqual("awaiting_checks", result["status"])

        # This reaches the real check_automatic_draft helper. The explicit
        # enrollment authorizes this exact revision root for the script draft.
        evaluated = learning_reflection.evaluate(
            self.config, self.db, result["lesson_id"], {}, [row], 19,
        )

        self.assertEqual("awaiting_review", evaluated["status"])
        self.assertNotIn("candidate_scope_denied", evaluated.get("reason", ""))

    def test_ab_required_script_candidate_stays_staged_without_running_a_b(self):
        _source, _version, row = self.make_script_skill()
        self.config["automation"]["ab_before_apply"] = True
        result = self.reflect_with_model(row, self.proposal(
            row, matches=["meeting-actions"], script_changes=[
                {"path": "scripts/format.py", "content": "def format_owner(owner):\n    return owner.strip()\n"},
            ]), [])
        from scripts.learning_reflection import evaluate
        with patch("scripts.learning_batch.create_candidate", side_effect=AssertionError("must not execute A/B")):
            evaluated = evaluate(self.config, self.db, result["lesson_id"], {}, [row], 19)
        self.assertEqual("awaiting_review", evaluated["status"])
        self.assertEqual([], learning_reflection.plan(self.db, self.config, existing=[]))

    def test_checked_script_candidate_uses_script_publisher_before_ab_paths(self):
        _source, _version, row = self.make_script_skill()
        self.config["automation"].update({"ab_before_apply": False, "auto_apply": True})
        result = self.reflect_with_model(row, self.proposal(
            row, matches=["meeting-actions"], script_changes=[
                {"path": "scripts/format.py", "content": "def format_owner(owner):\n    return owner.strip()\n"},
            ]), [])
        from types import ModuleType
        from scripts.learning_reflection import evaluate
        calls = []
        helper = ModuleType("scripts.learning_script_apply")
        def publish_script_draft(config, candidate, settings, *, origin, promotion_guard, review_evidence):
            calls.append((candidate["id"], settings, origin, review_evidence))
            with promotion_guard():
                pass
            return {"status": "applied_checked", "code_verification": "static_review"}
        helper.publish_script_draft = publish_script_draft
        with patch.dict(sys.modules, {"scripts.learning_script_apply": helper}), \
             patch("scripts.learning_batch.create_candidate", side_effect=AssertionError("must not run A/B")):
            evaluated = evaluate(self.config, self.db, result["lesson_id"], {}, [row], 19)
        self.assertEqual("applied_checked", evaluated["status"])
        self.assertEqual("static_review", evaluated["code_verification"])
        self.assertEqual([(result["candidate_id"], self.config["skills"]["meeting-actions"], "reflect",
                           [row["excerpt"]])], calls)

    def test_strict_ab_script_reflect_uses_approved_frozen_inputs_and_common_publisher(self):
        _source, version, row = self.make_script_skill()
        self.config["automation"].update({"ab_before_apply": True, "auto_apply": True})
        result = self.reflect_with_model(row, self.proposal(
            row, matches=["meeting-actions"], script_changes=[
                {"path": "scripts/format.py", "content": "def format_owner(owner):\n    return owner.strip()\n"},
            ]), [])
        from types import ModuleType
        from scripts.learning_observations import protected_session_cases, save_protected_cases
        from scripts.learning_reflection import evaluate
        name = "meeting-actions"
        inherited_fixture_hash = sha256(b"approved holdout-case\n").hexdigest()
        save_protected_cases(self.db, name, version, [{
            "id": "prior-case", "group": "inherited-family", "prompt": "Format holdout-case meeting notes.",
            "protect": True, "session_fixture_hashes": {"input.txt": inherited_fixture_hash},
        }])
        staged, snapshot = load_candidate(candidate_id=result["candidate_id"], state_dir=self.state)
        applied = {**staged, "status": "applied_checked", "code_verification": "static_review",
                   "script_ab": {"status": "passed"}}
        captured = []

        def approved_inputs(config, db, name, live, version, directory):
            frozen = Path(directory) / "snapshots/fixtures"
            frozen.mkdir(parents=True)
            cases = {}
            expected = {}
            for split, case_id in (("train", "train-case"), ("holdout", "holdout-case")):
                case_dir = frozen / case_id
                case_dir.mkdir()
                fixture = case_dir / "input.txt"
                fixture.write_text(f"approved {case_id}\n", encoding="utf-8")
                cases[case_id] = {
                    "id": case_id,
                    "prompt": f"Format {case_id} meeting notes.",
                    "group": case_id,
                    "files": [{"source": str(fixture), "destination": "input.txt", "role": "fixture"}],
                }
                expected[case_id] = {"input.txt": sha256(fixture.read_bytes()).hexdigest()}
            cases["train-case"]["protect"] = True
            return {"train": [cases["train-case"]], "holdout": [cases["holdout-case"]]}, expected

        helper = ModuleType("scripts.learning_script_apply")

        def publish_script_draft(config, candidate, settings, *, origin, promotion_guard,
                                 review_evidence, ab_inputs=None):
            self.assertEqual("reflect", origin)
            if ab_inputs is not None:
                self.assertEqual(["train-case"], [case["id"] for case in ab_inputs["train"]])
                self.assertEqual(["holdout-case"], [case["id"] for case in ab_inputs["holdout"]])
                self.assertEqual({"train-case", "holdout-case"}, ab_inputs["protected"])
                self.assertTrue(Path(ab_inputs["fixture_base"]).is_relative_to(self.state))
                for case in ab_inputs['train'] + ab_inputs['holdout']:
                    file, = case['files']
                    actual = sha256(Path(file['source']).read_bytes()).hexdigest()
                    self.assertEqual(actual, ab_inputs['fixture_hashes'][case['id']][file['destination']])
                ab_inputs["before_model"]()
            captured.append(ab_inputs)
            with promotion_guard():
                pass
            return applied

        helper.publish_script_draft = publish_script_draft
        with patch.dict(sys.modules, {"scripts.learning_script_apply": helper}), \
             patch("scripts.learning_periodic_evaluation.review_inputs", side_effect=approved_inputs), \
             patch("scripts.learning_batch.create_candidate", side_effect=AssertionError("must not execute candidate")):
            evaluated = evaluate(self.config, self.db, result["lesson_id"], {}, [row], 19)
            self.assertEqual("applied_checked", evaluated["status"])
            self.assertEqual(1, len(captured))
            protected = protected_session_cases(self.db, name, applied['candidate_hash'])
            self.assertEqual(['holdout-case'], [case['id'] for case in protected])
            self.assertEqual('inherited-family', protected[0]['group'])
            self.assertEqual(b'approved holdout-case\n', Path(protected[0]['files'][0]['source']).read_bytes())
            self.assertEqual({'input.txt': inherited_fixture_hash}, protected[0]['session_fixture_hashes'])

            # The publication record survives a failed journal transaction.
            self.db.rollback()
            self.assertEqual([], protected_session_cases(self.db, name, applied['candidate_hash']))
            with patch("scripts.learning_candidates.load_candidate", return_value=(applied, snapshot)):
                recovered = evaluate(self.config, self.db, result["lesson_id"], {}, [row], 20)
            self.assertEqual("applied_checked", recovered["status"])
            self.assertIsNone(captured[1])
            self.assertEqual(protected, protected_session_cases(self.db, name, applied['candidate_hash']))

        lesson = json.loads(self.db.execute(
            "SELECT lesson FROM learning_lessons WHERE id=?", (result["lesson_id"],)
        ).fetchone()["lesson"])
        self.assertEqual("applied_checked", lesson["verification_status"])
        self.assertEqual(load_candidate(candidate_id=result["candidate_id"], state_dir=self.state)[0]["candidate_hash"],
                         lesson["applied_version"])

    def test_strict_ab_focused_script_reflect_stages_for_scheduled_batch(self):
        _source, _version, row = self.make_script_skill()
        self.config["automation"].update({"ab_before_apply": True, "auto_apply": True})
        result = self.reflect_with_model(row, self.proposal(
            row, matches=["meeting-actions"], script_changes=[
                {"path": "scripts/format.py", "content": "def format_owner(owner):\n    return owner.strip()\n"},
            ]), [])
        self.config["automation_inputs"] = {"cases": {"meeting-actions": {
            "train": self.approve_holdout("train.json", [{"id": "train-case", "prompt": "Train case."}]),
            "holdout": self.approve_holdout("holdout.json", [
                {"id": "holdout-case", "prompt": "Independent holdout case."},
            ]),
        }}}
        planned = learning_reflection.plan(self.db, self.config, existing=[])
        self.assertEqual("reflect-verify", planned[0]["operation"])
        from scripts.learning_reflection import evaluate
        with patch("scripts.learning_batch.create_candidate", side_effect=AssertionError("must not run A/B")):
            evaluated = evaluate(self.config, self.db, result["lesson_id"], {}, [row], 19, focused_review=True)
        self.assertEqual("awaiting_review", evaluated["status"])
        self.assertIn("scheduled approved A/B", evaluated["reason"])
        from scripts.learning_dispatch import PartialValidation
        with patch('scripts.learning_script_apply.publish_script_draft',
                   side_effect=PartialValidation('OpenCode stopped after the first comparison')) as publish:
            stopped = evaluate(self.config, self.db, result['lesson_id'], {}, [row], 20)
            publish.assert_called_once()
            self.assertEqual('incomplete', stopped['ab'])
            self.assertFalse(learning_reflection.plan(self.db, self.config, existing=[]))

    def test_strict_ab_recovery_uses_saved_receipt_without_rebuilding_inputs(self):
        _source, _version, row = self.make_script_skill()
        self.config["automation"].update({"ab_before_apply": True, "auto_apply": True})
        result = self.reflect_with_model(row, self.proposal(
            row, matches=["meeting-actions"], script_changes=[
                {"path": "scripts/format.py", "content": "def format_owner(owner):\n    return owner.strip()\n"},
            ]), [])
        candidate, _ = load_candidate(candidate_id=result["candidate_id"], state_dir=self.state)
        candidate["status"] = "applying"
        candidate["script_ab"] = {"status": "passed", "binding": "saved-exact-proof"}
        from scripts.learning_candidates import _save_candidate
        _save_candidate(self.state, candidate["id"], candidate, candidate["record_revision"])

        from types import ModuleType
        from scripts.learning_reflection import evaluate
        helper = ModuleType("scripts.learning_script_apply")
        observed = []

        def publish_script_draft(config, candidate, settings, *, origin, promotion_guard,
                                 review_evidence, ab_inputs=None):
            observed.append((candidate["status"], candidate["script_ab"], ab_inputs))
            with promotion_guard():
                pass
            return {"status": "applied_checked"}

        helper.publish_script_draft = publish_script_draft
        with patch.dict(sys.modules, {"scripts.learning_script_apply": helper}), \
             patch("scripts.learning_periodic_evaluation.review_inputs",
                   side_effect=AssertionError("recovery must reuse the saved receipt")):
            evaluated = evaluate(self.config, self.db, result["lesson_id"], {}, [row], 19)

        self.assertEqual("applied_checked", evaluated["status"])
        self.assertEqual([("applying", {"status": "passed", "binding": "saved-exact-proof"}, None)], observed)

    def test_opencode_empty_catalog_decides_matches_without_the_model(self):
        self.config["automation"]["harnesses"] = {"opencode": {"model": "openai/test-model"}}
        row = self.add_turn()
        proposal = self.proposal(row)
        proposal["matches"] = ["Preserve the exact owner label in action lists."]
        calls = []

        result = self.reflect_with_model(row, proposal, calls)

        self.assertEqual("awaiting_checks", result["status"])
        self.assertEqual([], result["targets"])
        schema = calls[0][3]["output_schema"]
        self.assertNotIn("matches", schema["required"])
        self.assertNotIn("matches", schema["properties"])
        self.assertNotIn("script_changes", schema["required"])
        candidate, _ = load_candidate(candidate_id=result["candidate_id"], state_dir=self.state)
        self.assertEqual("new", candidate["kind"])

    def test_opencode_unknown_match_is_rejected_when_catalog_has_a_skill(self):
        self.config["automation"]["harnesses"] = {"opencode": {"model": "openai/test-model"}}
        source = self.root / ".agents/skills/existing"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text(
            "---\nname: existing\ndescription: Create an action list from meeting notes.\n---\n",
            encoding="utf-8",
        )
        row = self.add_turn()
        proposal = self.proposal(row)
        proposal["matches"] = ["Preserve the exact owner label in action lists."]
        calls = []

        result = self.reflect_with_model(row, proposal, calls)

        self.assertEqual("blocked", result["status"])
        self.assertIn("matches", calls[0][3]["output_schema"]["required"])
        self.assertIsNone(self.db.execute("SELECT candidate_id FROM learning_lessons").fetchone()[0])

    def test_ambiguous_attribution_and_missing_signal_do_not_call_model(self):
        ambiguous = self.add_turn(ambiguous=True)
        calls = []
        result = self.reflect_with_model(ambiguous, self.proposal(ambiguous), calls)
        self.assertEqual("needs_review", result["status"])
        self.assertEqual([], calls)

        missing = self.add_turn(index=1, reviewed=False, excerpt="Thanks.", prompt="One-off instruction.")
        no_signal = learning_reflection.reflect(self.config, self.db, missing["topic"], [missing], 20, "item-2")
        self.assertEqual("no_evidence", no_signal["status"])
        self.assertEqual([], calls)

    def test_basic_evidence_requires_a_cited_durable_rule_and_preserves_required_literals(self):
        row = self.add_turn(excerpt=("Always preserve the exact `--source-date` flag in "
                                     "plugins/skillcraft/scripts/run.py."))
        proof = learning_reflection.basic_evidence(
            [row], {"source_ids": [row["id"]]},
            "Always preserve the `--source-date` flag in plugins/skillcraft/scripts/run.py.",
        )
        self.assertEqual("explicit_durable_correction", proof["kind"])
        self.assertEqual([row["id"]], proof["source_ids"])
        self.assertEqual(["--source-date", "plugins/skillcraft/scripts/run.py"], proof["required_details"])

        with self.assertRaisesRegex(ValueError, "dropped required teaching details"):
            learning_reflection.basic_evidence(
                [row], {"source_ids": [row["id"]]}, "Preserve the source date flag."
            )

    def test_basic_evidence_uses_only_cited_signals_and_rejects_generic_feedback(self):
        explicit = self.add_turn(index=1, excerpt="Always keep the owner label on each action.")
        generic = self.add_turn(index=2, excerpt="Thanks, this is helpful.")
        proof = learning_reflection.basic_evidence(
            [explicit, generic], {"source_ids": [explicit["id"]]},
            "Always keep the owner label on each action.",
        )
        self.assertEqual([explicit["id"]], proof["source_ids"])
        with self.assertRaisesRegex(ValueError, "does not prove"):
            learning_reflection.basic_evidence(
                [generic], {"source_ids": [generic["id"]]}, "Thanks, this is helpful."
            )

    def test_basic_evidence_recognizes_russian_durable_corrections(self):
        signal = "Всегда сохраняй метку владельца для каждого действия."
        row = self.add_turn(excerpt=signal)
        proof = learning_reflection.basic_evidence([row], {"source_ids": [row["id"]]}, signal)
        self.assertEqual("explicit_durable_correction", proof["kind"])

    def test_basic_evidence_accepts_a_concrete_native_verified_result(self):
        row = self.add_turn(kind="success", reviewed=False, excerpt="The approved result passed.")
        details = json.loads(row["details"])
        details.update({
            "proof": {"provenance": "native", "case_id": "case-1", "input_hash": "hash-1",
                      "artifacts": ["artifact-1"]},
            "case": {"expectations": ["owner present"]},
        })
        self.db.execute("UPDATE observations SET details=? WHERE id=?", (json.dumps(details), row["id"]))
        self.db.commit()
        row = self.db.execute("SELECT * FROM observations WHERE id=?", (row["id"],)).fetchone()

        proof = learning_reflection.basic_evidence(
            [row], {"source_ids": [row["id"]]}, "Owner is present in the result."
        )
        self.assertEqual("concrete_verified_result", proof["kind"])
        self.assertEqual(["owner present"], proof["signals"][0]["expectations"])

    def test_cheap_autogate_resumes_staged_lessons_without_a_b_cases_and_stops_after_review(self):
        row = self.add_turn()
        calls = []
        result = self.reflect_with_model(row, self.proposal(row), calls)
        self.config["automation"].update({"ab_before_apply": False, "auto_apply": True})

        planned = learning_reflection.plan(self.db, self.config, existing=[])
        self.assertEqual(["reflect-verify"], [item["operation"] for item in planned])
        self.assertEqual(result["lesson_id"], planned[0]["topic"])

        lesson = self.db.execute("SELECT lesson FROM learning_lessons WHERE id=?", (result["lesson_id"],)).fetchone()
        outcome = json.loads(lesson["lesson"])
        outcome["verification_status"] = "needs_review"
        self.db.execute("UPDATE learning_lessons SET lesson=? WHERE id=?",
                        (json.dumps(outcome), result["lesson_id"]))
        self.db.commit()
        self.assertEqual([], learning_reflection.plan(self.db, self.config, existing=[]))

    def test_immediate_checked_publication_waits_for_related_pending_correction(self):
        self.config['automation'].update({'ab_before_apply': False, 'auto_apply': True})
        rows = [self.add_turn(index=index) for index in range(6)]
        reversing = self.add_turn(index=6, excerpt='Never preserve the owner label; leave it blank.')
        proposal = self.proposal(rows[0])
        proposal['source_ids'] = [row['id'] for row in rows]
        calls = []
        with (patch('scripts.runtime.require_model_consent'),
              patch('scripts.runtime.run_model', side_effect=self.fake_model(proposal, calls)),
              patch('scripts.learning_worker.approved_runner', return_value=nullcontext())):
            result = learning_reflection.reflect(self.config, self.db, rows[0]['topic'], rows, 17, 'item-1')
        self.assertEqual('awaiting_checks', result['status'])
        self.assertEqual(['reflect'], [item['operation'] for item in
                         learning_reflection.plan(self.db, self.config, existing=[])])

        publication = []
        def checked_publish(*args, promotion_guard):
            try:
                with promotion_guard():
                    publication.append(args)
            except learning_reflection.ReviewConflict as error:
                return {'status': 'awaiting_review', 'reason': str(error)}
            return {'status': 'applied_checked'}

        with patch('scripts.learning_basic.publish', side_effect=checked_publish):
            evaluated = learning_reflection.evaluate(
                self.config, self.db, result['lesson_id'], {}, rows, 19,
            )

        self.assertEqual([], publication, f'pending correction {reversing["id"]} must prevent initial publication')
        self.assertEqual('awaiting_review', evaluated['status'])

    def test_archived_rule_is_rechecked_before_automatic_publication_and_retry(self):
        from scripts.learning_basic import review
        from scripts.history_sources import HistorySource
        from scripts.learning_history import _store_observations, history_observations

        (self.home / '.codex').mkdir()
        (self.root / '.skillcraft').mkdir()  # The final receipt takes the actual enrollment lock.
        self.config.update(fingerprint='policy-1', automation_inputs={}, excluded_skills=[])
        self.config['automation'].update(ab_before_apply=False, auto_apply=True)
        instruction = ('For future sessions, when preparing meeting action lists, '
                       'always preserve the owner label and include source dates.')
        text = 'Remember: ' + instruction
        source = {'session': 'session-1', 'turns': [{'id': 'teaching', 'user': text, 'assistant': 'Understood.'}]}
        imported, _ = history_observations([source], ['teaching'])
        self.assertEqual(1, _store_observations(self.db, imported)[0])
        self.db.commit()
        row = self.db.execute('SELECT * FROM observations').fetchone()
        result = self.reflect_with_model(row, self.proposal(row), [])
        self.assertEqual('awaiting_checks', result['status'])
        candidate, snapshot = load_candidate(state_dir=self.state, candidate_id=result['candidate_id'])
        target = Path(candidate['target_path'])
        content = (snapshot / 'SKILL.md').read_text(encoding='utf-8')
        self.assertIn(instruction, content)
        lesson = json.loads(self.db.execute('SELECT lesson FROM learning_lessons').fetchone()[0])
        lesson['lesson_id'] = result['lesson_id']
        incomplete = self.root / 'incomplete'
        incomplete.mkdir()
        (incomplete / 'SKILL.md').write_text(content.replace(' and include source dates', ''), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'deterministic rendering'):
            review(self.config, self.db, [row], lesson, candidate, incomplete)

        def catalog(path, *, harness):
            return {'path': str(path), 'hash': tree_hash(path), 'harness': harness, 'enabled': True}

        owner_input = {'turn': 'teaching', 'text': text}
        revoked = {'turn': 'new-turn', 'text': 'I withdraw the rule from my previous message.'}
        restored = {'turn': 'restored', 'text': text}
        with (patch('scripts.learning.config_for', return_value=self.config),
              patch('scripts.learning_history._approved_scope', return_value=self.config),
              patch('scripts.learning_automation.automation_approval', return_value={}),
              patch('scripts.learning_profile.automation_approval', return_value={}),
              patch('scripts.learning_batch.approved_catalog_probe', return_value=catalog),
              patch('scripts.runtime.require_model_consent'),
              patch('scripts.learning_batch.create_candidate', side_effect=AssertionError('A/B is disabled')),
              patch('scripts.learning_history._read_history') as read):
            read.return_value = [{**source, 'owner_inputs': [owner_input, revoked]}]
            failed = learning_reflection.evaluate(self.config, self.db, result['lesson_id'], {}, [row], 19)
            self.assertEqual('awaiting_review', failed['status'], failed)
            self.assertIn('later owner turn', failed['reason'])
            self.assertFalse(target.exists())
            checked = {**self.config, 'history_source': HistorySource('codex', self.home / '.codex')}
            read.assert_called_once_with(checked, ['session-1'], ['teaching'], include_owner_input=True)

            read.return_value = [{**source, 'owner_inputs': [owner_input, {'turn': 'opaque', 'text': None}]}]
            unconfirmed = learning_reflection.evaluate(self.config, self.db, result['lesson_id'], {}, [row], 20)
            self.assertEqual('awaiting_review', unconfirmed['status'], unconfirmed)
            self.assertFalse(target.exists())

            changed_source = {**owner_input, 'text': 'Remember: For future sessions, always preserve reviewer labels.'}
            read.return_value = [{**source, 'owner_inputs': [changed_source, restored]}]
            changed = learning_reflection.evaluate(self.config, self.db, result['lesson_id'], {}, [row], 21)
            self.assertEqual('awaiting_review', changed['status'], changed)
            self.assertIn('original archived owner instruction', changed['reason'])
            self.assertFalse(target.exists())

            read.return_value = [{**source, 'owner_inputs': [owner_input, revoked, restored]}]
            with patch('scripts.learning_history._approved_scope', side_effect=[
                    self.config, {**self.config, 'fingerprint': 'revoked-policy'}]):
                stale = learning_reflection.evaluate(self.config, self.db, result['lesson_id'], {}, [row], 22)
            self.assertEqual('awaiting_review', stale['status'], stale)
            self.assertIn('Learning approval changed', stale['reason'])
            self.assertFalse(target.exists())

            published = learning_reflection.evaluate(self.config, self.db, result['lesson_id'], {}, [row], 23)
            self.assertEqual('applied_checked', published['status'], published)
            self.assertEqual('skipped', published['ab'])
            self.assertEqual(candidate['candidate_hash'], tree_hash(target))
            self.assertIn(instruction, (target / 'SKILL.md').read_text(encoding='utf-8'))
            self.assertEqual(5, read.call_count)

    def test_scheduled_batch_recovers_applying_candidate_with_related_correction(self):
        import shutil
        from scripts.learning_batch import run_batch
        from scripts.learning_candidates import _save_candidate

        self.config['automation'].update({'ab_before_apply': False, 'auto_apply': True,
                                          'max_candidates_per_batch': 1})
        row = self.add_turn(index=0)
        calls = []
        reflected = self.reflect_with_model(row, self.proposal(row), calls)
        pending = self.add_turn(index=1, excerpt='Never preserve the owner label; leave it blank.')
        candidate, staged = load_candidate(candidate_id=reflected['candidate_id'], state_dir=self.state)
        target = Path(candidate['target_path'])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(staged, target)
        candidate['status'] = 'applying'
        _save_candidate(self.state, candidate['id'], candidate, candidate['record_revision'])

        lesson_sources = json.loads(self.db.execute(
            'SELECT source_rows FROM learning_lessons WHERE id=?', (reflected['lesson_id'],)
        ).fetchone()['source_rows'])
        self.assertNotIn(pending['id'], lesson_sources)
        planned = learning_reflection.plan(self.db, self.config, existing=[])
        self.assertEqual('reflect-verify', planned[0]['operation'])

        with patch('scripts.learning_reflection.evaluate', return_value={'status': 'applied_checked'}) as evaluate:
            report = run_batch(self.config, self.db, update=self.fail,
                               now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        evaluate.assert_called_once()
        self.assertEqual('reflect-verify', report['items'][0]['operation'])
        self.assertEqual('applied_checked', report['items'][0]['result']['status'])

    def test_scheduled_batch_records_finalized_publication_with_related_correction(self):
        import shutil
        from scripts.learning_batch import run_batch
        from scripts.learning_candidates import _save_candidate

        self.config['automation'].update({'ab_before_apply': False, 'auto_apply': True,
                                          'max_candidates_per_batch': 1})
        row = self.add_turn()
        reflected = self.reflect_with_model(row, self.proposal(row), [])
        self.add_turn(index=1, excerpt='Never preserve the owner label; leave it blank.')
        candidate, staged = load_candidate(candidate_id=reflected['candidate_id'], state_dir=self.state)
        target = Path(candidate['target_path'])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(staged, target)
        candidate['status'] = 'applied_checked'
        _save_candidate(self.state, candidate['id'], candidate, candidate['record_revision'])

        with patch.object(learning_reflection, '_publication_conflict', side_effect=AssertionError('Already published')):
            report = run_batch(self.config, self.db, update=self.fail,
                               now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual('reflect-verify', report['items'][0]['operation'])
        saved = self.db.execute('SELECT lesson FROM learning_lessons WHERE id=?', (reflected['lesson_id'],)).fetchone()
        self.assertEqual(candidate['candidate_hash'], json.loads(saved['lesson'])['applied_version'])

    def test_publication_guard_honors_a_contradiction_from_a_previous_policy(self):
        self.config['automation'].update({'ab_before_apply': False, 'auto_apply': True})
        row = self.add_turn()
        reflected = self.reflect_with_model(row, self.proposal(row), [])
        self.db.execute('INSERT INTO learning_lessons VALUES (?,?,?,?,?,?,?)',
                        ('older-conflict', learning_reflection.POLICY - 1, row['topic'], '[]', '[]',
                         json.dumps({'topic': row['topic'], 'contradiction': True, 'targets': []}), None))
        self.assertEqual('A related contradictory rule still needs review',
                         learning_reflection._publication_conflict(self.db, self.config, reflected))

    def test_focused_strict_review_drafts_without_ab_or_publication(self):
        from scripts.learning_batch import run_batch

        self.config['automation'].update({'ab_before_apply': True, 'auto_apply': True})
        approved = {
            'train': self.approve_holdout('train.json', [{'id': 'train', 'prompt': 'Independent training prompt.'}]),
            'holdout': self.approve_holdout('holdout.json', [{'id': 'holdout', 'prompt': 'Independent holdout prompt.'}]),
        }
        self.config['automation_inputs'] = {'cases': {'meeting-actions': approved}}
        row = self.add_turn()
        model_calls = []
        create_calls = []
        with (patch('scripts.runtime.require_model_consent'),
              patch('scripts.runtime.run_model', side_effect=self.fake_model(self.proposal(row), model_calls)),
              patch('scripts.learning_worker.approved_runner', return_value=nullcontext()),
              patch('scripts.learning_batch.create_candidate', side_effect=lambda *args, **kwargs:
                    create_calls.append((args, kwargs)) or {'status': 'qualified'})):
            report = run_batch(self.config, self.db, update=self.fail, now=datetime(2026, 1, 1, tzinfo=timezone.utc),
                               reflect_topic=row['topic'])

        self.assertEqual(1, len(model_calls), 'focused review should still draft the reflection')
        self.assertEqual([], create_calls, 'focused review must not start strict A/B')
        self.assertEqual('awaiting_review', report['items'][0]['result']['status'])

        # A worker restart loses the CLI argument, so the persisted manual topic
        # must continue to keep this unfinished focused item in draft-only mode.
        self.db.execute("UPDATE learning_batches SET status='running'")
        self.db.execute("UPDATE learning_batch_items SET status='pending',result=NULL")
        self.db.commit()
        resumed = run_batch(self.config, self.db, update=self.fail,
                            now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual([], create_calls, 'resumed focused work must remain draft-only')
        self.assertEqual('awaiting_review', resumed['items'][0]['result']['status'])
        with patch('scripts.learning_batch.create_candidate', side_effect=lambda *args, **kwargs:
                   create_calls.append((args, kwargs)) or {'status': 'qualified'}):
            scheduled = run_batch(self.config, self.db, update=self.fail,
                                  now=datetime(2026, 1, 9, tzinfo=timezone.utc))
        self.assertEqual(1, len(create_calls), 'the next scheduled batch may run strict A/B')
        self.assertEqual('qualified', scheduled['items'][0]['result']['status'])

    def test_existing_focused_draft_remains_eligible_for_scheduled_ab(self):
        from scripts.learning_batch import run_batch

        self.config['automation'].update({'ab_before_apply': True, 'auto_apply': True})
        approved = {
            'train': self.approve_holdout('existing-train.json', [
                {'id': 'train', 'prompt': 'Independent training request.'},
            ]),
            'holdout': self.approve_holdout('existing-holdout.json', [
                {'id': 'holdout', 'prompt': 'Independent holdout request.'},
            ]),
        }
        self.config['automation_inputs'] = {'cases': {'meeting-actions': approved}}
        row = self.add_turn()
        draft = self.reflect_with_model(row, self.proposal(row), [])
        self.assertEqual('awaiting_checks', draft['status'])

        create_calls = []
        with patch('scripts.learning_batch.create_candidate', side_effect=lambda *args, **kwargs:
                   create_calls.append((args, kwargs)) or {'status': 'qualified'}):
            focused = run_batch(self.config, self.db, update=self.fail,
                                now=datetime(2026, 1, 1, tzinfo=timezone.utc), reflect_topic=row['topic'])
        self.assertEqual('reflect-verify', focused['items'][0]['operation'])
        self.assertEqual('awaiting_review', focused['items'][0]['result']['status'])
        self.assertEqual([], create_calls, 'focused review must leave an existing strict draft for later A/B')

        with patch('scripts.learning_batch.create_candidate', side_effect=lambda *args, **kwargs:
                   create_calls.append((args, kwargs)) or {'status': 'qualified'}):
            scheduled = run_batch(self.config, self.db, update=self.fail,
                                  now=datetime(2026, 1, 9, tzinfo=timezone.utc))
        self.assertEqual(1, len(create_calls), 'scheduled verification must not be hidden by focused await state')
        self.assertEqual('reflect-verify', scheduled['items'][0]['operation'])
        self.assertEqual('qualified', scheduled['items'][0]['result']['status'])

    def test_new_skill_catalog_stays_inside_project_and_home_scope(self):
        personal = self.home / ".agents/skills/private-guide"
        personal.mkdir(parents=True)
        (personal / "SKILL.md").write_text(
            "---\nname: private-guide\ndescription: A home skill.\n---\nHome content.\n", encoding="utf-8")
        sibling = self.root.parent / "other-project"
        other = sibling / ".agents/skills/other-guide"
        other.mkdir(parents=True)
        (other / "SKILL.md").write_text(
            "---\nname: other-guide\ndescription: A sibling skill.\n---\nOther content.\n", encoding="utf-8")
        row = self.add_turn()
        proposal = self.proposal(row)
        calls = []
        result = self.reflect_with_model(row, proposal, calls)
        self.assertEqual("awaiting_checks", result["status"])
        prompt = calls[0][0]
        self.assertIn('"private-guide"', prompt)
        self.assertNotIn('"other-guide"', prompt)

    def test_scheduled_batch_reuses_draft_and_withholds_holdout_from_model(self):
        from scripts.learning_batch import run_batch
        from scripts.hermes_runner import validate_output_schema

        row = self.add_turn()
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        # This test exercises scheduling and the real verification handoff.
        # Native runner outputs are covered by the separate harness checks.
        self.config["automation"]["harnesses"] = {
            "hermes": {"model": "test:model"}, "codex": {"model": "test-model"},
            "opencode": {"model": "test/model"},
        }
        source = self.config["root"]
        approved = {}
        for split in ("train", "holdout"):
            case = {"id": split, "prompt": f"Independent {split} request",
                    "expectations": ["owner present"]}
            content = json.dumps({"evals": [case]}).encode()
            dataset = source / f"{split}.json"
            dataset.write_bytes(content)
            approved[split] = {"path": dataset.name, "sha256": sha256(content).hexdigest(), "fixtures": {}}

        proposal = self.proposal(row)
        del proposal["matches"]
        metadata, body = parse_frontmatter(proposal["skill_md"], required=True)
        proposal.update(description=metadata["description"], skill_md=body)
        calls = []
        with (patch("scripts.runtime.run_model", side_effect=self.fake_model(proposal, calls)),
              patch("scripts.learning_worker.approved_runner", return_value=nullcontext())):
            draft = run_batch(self.config, self.db, update=self.fail, reload_config=lambda: self.config, now=now)
            candidate_id = draft["items"][0]["result"]["candidate"]["candidate_id"]
            self.assertEqual("awaiting_checks", draft["status"])
            self.assertEqual(1, len(calls))
            self.assertNotIn("Independent holdout request", calls[0][0])
            self.assertIn("Return exactly one JSON object", calls[0][0])
            self.assertIn('"source_ids"', calls[0][0])
            validate_output_schema(proposal, calls[0][3]["output_schema"])
            self.assertEqual([], learning_reflection.plan(self.db, self.config, existing=[]))

            self.config["automation_inputs"] = {"cases": {"meeting-actions": approved}}
            def verify(**kwargs):
                self.assertEqual(candidate_id, kwargs["candidate_id"])
                self.assertEqual(["train", "holdout"], [case["id"] for case in
                                 json.loads(kwargs["evals"].read_text())["evals"]])
                return {"trusted_pass": True, "reason": "passed", "candidate": {
                    "verification": {"quality_evidence": {"improved": [{"case_id": "holdout"}]},
                                     "workspace": str(kwargs["workspace"])}}, "report": {}}

            matrix = {("holdout", "owner present"): {"with_skill": [True] * 3}}
            trigger_harnesses = []

            def trigger(_source, _evals, workspace, _model, *, harness, **_kwargs):
                trigger_harnesses.append(harness)
                workspace.mkdir()
                (workspace / "report.html").write_text("<p>Native selection</p>", encoding="utf-8")
                return {"summary": {"controlled": True, "tp": 1, "tn": 1, "fp": 0,
                                    "fn": 0, "valid": 2, "errors": 0}}

            with (patch("scripts.learning_candidates.verify_candidate", side_effect=verify) as verify_model,
                  patch("scripts.learning_candidates._check_matrix", return_value=(matrix, None)),
                  patch("scripts.run_eval.run_eval", side_effect=trigger)):
                result = run_batch(self.config, self.db, update=self.fail,
                                   reload_config=lambda: self.config, now=now.replace(day=9))
            self.assertEqual(3, verify_model.call_count)
            self.assertEqual(["hermes", "codex", "opencode"], trigger_harnesses)
            self.assertEqual(1, len(calls))
        self.assertEqual("qualified", result["items"][0]["result"]["status"])
        self.assertFalse((source / ".agents/skills/meeting-actions").exists())

    def test_conflicting_lesson_stops_pending_automatic_verification(self):
        first = self.add_turn()
        calls = []
        self.reflect_with_model(first, self.proposal(first), calls)
        second = self.add_turn(index=1, excerpt="Always leave the owner field blank.")
        self.config["automation_inputs"] = {"cases": {"meeting-actions": {"train": {}, "holdout": {}}}}
        self.assertEqual(["reflect"], [item["operation"] for item in
                         learning_reflection.plan(self.db, self.config, existing=[])])
        conflict = self.reflect_with_model(second, self.proposal(second, decision="conflict"), calls, batch_id=18)
        self.assertTrue(conflict["contradiction"])
        self.assertEqual([], learning_reflection.plan(self.db, self.config, existing=[]))

    def test_approved_skill_model_can_return_without_a_new_scope(self):
        from scripts.learning_batch import _scope_hash, run_batch

        name = 'meeting-actions'
        source = self.root / '.agents/skills' / name
        source.mkdir(parents=True)
        (source / 'SKILL.md').write_text('---\nname: meeting-actions\ndescription: Check owners.\n---\nKeep owners.\n')
        harnesses = self.config['automation'].pop('harnesses')
        row = self.add_turn(skill=name, version=tree_hash(source))
        scope = _scope_hash(self.config)
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with patch('scripts.runtime.run_model') as model:
            for day in (1, 9):
                missing = run_batch(self.config, self.db, now=now.replace(day=day), update=self.fail)
                self.assertEqual('reflection_preflight_error', missing['items'][0]['result']['status'])
            model.assert_not_called()
        # The same correction may already have the old, unclassified blocker in a local journal.
        self.db.execute("UPDATE learning_batch_items SET result=?", (json.dumps({
            'status': 'blocked', 'candidate': {'status': 'blocked',
                                               'reason': 'Configure an approved model for reflection'}}),))
        self.config['skills'][name] = {'source': '.agents/skills/meeting-actions', 'harnesses': harnesses}
        self.assertEqual(scope, _scope_hash(self.config))
        calls = []
        with patch('scripts.runtime.run_model', side_effect=self.fake_model(self.proposal(row, decision='skip'), calls)):
            recovered = run_batch(self.config, self.db, now=now.replace(day=17), update=self.fail)
            self.assertEqual('nothing_to_save', recovered['items'][0]['result']['status'])
            self.assertEqual([], run_batch(self.config, self.db, now=now.replace(day=25), update=self.fail)['items'])
        self.assertEqual(['offline-test-model'], [call[2] for call in calls])

    def test_model_diagnostics_distinguish_discovery_and_joint_approval(self):
        row = self.add_turn()
        self.config['automation']['harnesses'] = {}
        self.config['managed_defaults'] = True
        missing = self.reflect_with_model(row, {}, [])
        self.assertEqual('waiting_for_native_model', missing['model_failure']['category'])
        self.config.update(managed_defaults=False, task_profile=self.home, profile_harnesses={
            'codex': {'model': 'different-model'}})
        self.config['automation']['harnesses'] = {'codex': {'model': 'project-model'}}
        blocked = self.reflect_with_model(row, {}, [])
        self.assertEqual('no_common_model', blocked['model_failure']['category'])
        self.assertEqual('not_sent', blocked['model_failure']['dispatch'])
        self.assertEqual(0, self.db.execute('SELECT COUNT(*) FROM learning_lessons').fetchone()[0])

    def test_failed_responses_persist_only_safe_recovery_advice(self):
        from scripts.learning_batch import batch_status, run_batch

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.config['automation']['max_candidates_per_batch'] = 5
        for index in range(5):
            self.add_turn(index=index, topic=f'case-{index}')
        calls = []

        def model(prompt, output, model, **kwargs):
            calls.append(model)
            output.mkdir(parents=True)
            index = len(calls) - 1
            if index == 0:
                return {'status': 'failed', 'error': 'private detail 401', 'error_code': 'private-code'}
            if index == 1:
                return {'status': 'timed_out', 'harness': 'codex', 'turn_id': 'private-turn', 'error': 'private detail'}
            if index == 2:
                return {'status': 'completed'}
            (output / 'response.txt').write_text('' if index == 3 else 'private detail')
            return {'status': 'completed'}

        with patch('scripts.runtime.run_model', side_effect=model):
            result = run_batch(self.config, self.db, now=now, update=self.fail)
            self.assertEqual('blocked', result['status'])
            lessons = learning_reflection.lesson_view(self.config, self.db)
            self.assertEqual(5, len(lessons))
            reports = [item['result']['candidate'] for item in result['items']]
            self.assertEqual(['unknown', 'timeout', 'missing_response', 'empty_response', 'invalid_response'],
                             [item['model_failure']['category'] for item in reports])
            self.assertTrue(all(item['model_failure']['retry'] == 'review_required'
                                and item['model_failure']['provider_charge'] == 'unknown'
                                and 'inspect' in item['reason'].lower() for item in lessons))
            view = json.dumps([lessons, batch_status(self.config, self.db, now=now)])
            self.assertNotIn('private detail', view)
            self.assertNotIn('private-code', view)
            self.assertNotIn('private-turn', view)
            self.assertEqual('unknown', reports[0]['model_failure']['dispatch'])
            self.assertEqual('sent', reports[1]['model_failure']['dispatch'])
            self.config['automation']['harnesses']['codex']['model'] = 'changed'
            self.assertEqual([], run_batch(self.config, self.db, now=now.replace(day=9), update=self.fail)['items'])
            self.assertEqual(5, len(calls))

    def test_model_exception_does_not_expose_provider_text_or_justify_a_retry(self):
        from scripts.learning_batch import run_batch

        self.add_turn()
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with patch('scripts.runtime.run_model', side_effect=RuntimeError('sensitive provider detail')) as model:
            report = run_batch(self.config, self.db, now=now, update=self.fail)
            self.assertEqual('blocked', report['status'])
            self.assertEqual('interrupted', report['items'][0]['result']['candidate']['model_failure']['category'])
            self.assertNotIn('sensitive provider detail', json.dumps(report))
            run_batch(self.config, self.db, now=now.replace(day=9), update=self.fail)
            model.assert_called_once()

    def test_preflight_failure_does_not_consume_feedback(self):
        from scripts.learning_batch import run_batch

        row = self.add_turn()
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with (patch("scripts.runtime.run_model", return_value={"status": "preflight_error"}),
              patch("scripts.learning_worker.approved_runner", return_value=nullcontext())):
            blocked = run_batch(self.config, self.db, update=self.fail, reload_config=lambda: self.config, now=now)
        self.assertEqual("blocked", blocked["status"])
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM learning_lessons").fetchone()[0])
        calls = []
        with (patch("scripts.runtime.run_model", side_effect=self.fake_model(self.proposal(row), calls)),
              patch("scripts.learning_worker.approved_runner", return_value=nullcontext())):
            retried = run_batch(self.config, self.db, update=self.fail,
                                reload_config=lambda: self.config, now=now.replace(day=9))
        self.assertEqual("awaiting_checks", retried["status"])
        self.assertEqual(1, len(calls))

    def test_bound_skill_optimizer_override_uses_approved_cross_harness_profile(self):
        source = self.root / ".agents/skills/meeting-actions"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text(
            "---\nname: meeting-actions\ndescription: Create a meeting action list.\n---\n"
            "# Rules\n\nKeep the owner label.\n", encoding="utf-8")
        version = tree_hash(source)
        home = self.home / "hermes-profile"
        self.config["skills"] = {"meeting-actions": {
            "source": ".agents/skills/meeting-actions",
            "harnesses": {"codex": {"model": "codex-eval-model"}},
            "optimizer": {"harness": "hermes", "model": "test:optimizer-model", "home": str(home)},
        }}
        row = self.add_turn(skill="meeting-actions", version=version)
        proposal = self.proposal(row, matches=["meeting-actions"], old_text="Keep the owner label.",
                                 new_text="Keep the owner label on every action.")
        calls = []
        with (patch("scripts.runtime.require_model_consent"),
              patch("scripts.runtime.run_model", side_effect=self.fake_model(proposal, calls)),
              patch("scripts.learning_worker.approved_runner", return_value=nullcontext()) as runner):
            result = learning_reflection.reflect(self.config, self.db, row["topic"], [row], 21, "item-1")

        self.assertEqual("awaiting_checks", result["status"])
        runner.assert_called_once_with(
            self.config, "hermes", {"model": "test:optimizer-model", "home": str(home)},
            skill_name="meeting-actions")
        self.assertEqual("test:optimizer-model", calls[0][2])
        self.assertEqual("hermes", calls[0][3]["harness"])


if __name__ == "__main__":
    unittest.main()
