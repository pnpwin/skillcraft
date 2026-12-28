from contextlib import closing
import json
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import isolated_home
from scripts.learning import SCHEMA as JOURNAL_SCHEMA
from scripts.learning_batch import batch_status, due, run_batch


class LearningBatchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_home())
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "state"
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        (self.root / "skills" / "demo").mkdir(parents=True)
        (self.root / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\n", encoding="utf-8")
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.config = {
            "state": self.state,
            "root": self.root,
            "skills": {"demo": {"source": "skills/demo"}},
            "automation": {"create": True, "improve": True, "interval_days": 7,
                           "max_candidates_per_batch": 3, "new_skill": {}},
        }
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def add_observation(self, *, topic="topic-a", session, independent, kind="success", verified=True):
        self.db.execute(
            "INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,independent,excerpt,details) "
            "VALUES(?,?,?,?,?,?,NULL,NULL,?,?,?)",
            (f"w-{session}-{independent}", "codex", session, f"t-{independent}", kind, topic,
             independent, "confirmed", json.dumps({"check": {"file": "artifact.txt"}} if verified else {})),
        )

    def test_no_evidence_never_calls_update_and_schedules_next_batch(self):
        self.db.execute("CREATE TABLE observations(id INTEGER PRIMARY KEY, skill TEXT, topic TEXT, kind TEXT, session TEXT, independent TEXT)")
        calls = []
        report = run_batch(self.config, self.db, update=lambda *args: calls.append(args), now=self.now)
        self.assertEqual("done", report["status"])
        self.assertEqual([], calls)
        self.assertEqual(0, report["candidate_count"])
        self.assertFalse(due(self.db, self.config["automation"], now=self.now.replace(day=2)))
        self.assertTrue(due(self.db, {**self.config["automation"], "interval_days": 1},
                            now=self.now.replace(day=2)))
        self.assertEqual("done", batch_status(self.config, self.db)["batch"]["status"])

    def test_daily_reflect_drains_backlog_and_preserves_a_slot_for_feedback(self):
        from datetime import timedelta
        from scripts.learning import SCHEMA as LEARNING_SCHEMA
        from scripts.learning_automation import parse_automation
        from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA, save_completed_turn

        self.db.executescript(LEARNING_SCHEMA)
        self.db.executescript(OBSERVATION_SCHEMA)
        self.config["selection"] = "all"
        self.config["automation"] = parse_automation({
            "selection": "all", "automation": {
                "create": True, "reflect": True, "ab_before_apply": False,
                "max_candidates_per_batch": 3,
                "periodic_review": {"mode": "audit"},
            },
        })

        def add_task(index):
            prompt = f"Task with exclusive bound version {index}"
            session, turn = f"session-{index}", f"task-{index}"
            bindings = json.dumps({"demo": f"version-{index}"})
            for role, excerpt, selected in (("user", prompt, "{}"), ("assistant", "Done.", bindings)):
                self.db.execute("INSERT INTO messages(harness,session,turn,role,bindings,excerpt) "
                                "VALUES('codex',?,?,?,?,?)", (session, turn, role, selected, excerpt))
            save_completed_turn(self.db, "codex", session, turn, "Done.",
                                json.loads(bindings), [])

        for index in range(13):
            add_task(index)
        self.db.execute("INSERT INTO observations(witness,harness,session,turn,kind,topic,independent,excerpt,details)"
                        "VALUES('feedback','codex','owner','rule','correction','handoff','owner-input',?,?)",
                        ("Always preserve the last column.", json.dumps({
                            "prompt": "Prepare the logistics handoff.",
                            "answer": "The last column was lost.", "review_turn": "owner-review",
                        })))
        self.db.commit()
        self.db.execute("PRAGMA query_only=ON")
        with self.subTest("status opens no write transaction and materializes no rows"):
            queue = batch_status(self.config, self.db, now=self.now)["reflect_queue"]
            self.assertEqual((13, 13, 0), (queue["ready_groups"], queue["ready_tasks"],
                                          queue["catchup_batches_available"]))
            self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM observations WHERE kind='task'").fetchone()[0])
        self.db.execute("PRAGMA query_only=OFF")

        seen = []

        def reflect(config, db, topic, rows, batch_id, name, **options):
            seen.extend(row["turn"] for row in rows)
            return {"status": "nothing_to_save"}

        def run(at):
            return run_batch(self.config, self.db, now=at, update=self.fail)

        with patch("scripts.learning_reflection.reflect", side_effect=reflect):
            self.assertEqual(3, run(self.now)["candidate_count"])
            self.assertEqual(["task-0", "task-12", "rule"], seen)
            catchup_time = self.now + timedelta(minutes=1)
            self.assertFalse(due(self.db, self.config["automation"], now=catchup_time))
            self.assertTrue(due(self.db, self.config["automation"], now=catchup_time, include_catchup=True))
            with self.subTest("an interrupted focused review keeps precedence over catch-up"):
                self.db.execute("SAVEPOINT focused_review")
                try:
                    self.db.execute("INSERT INTO learning_batches(status,created_at,updated_at,manual_topic,after_turn_id) "
                                    "VALUES('running','2026-01-01T00:01:00Z','2026-01-01T00:01:00Z','focused',1)")
                    self.assertFalse(due(self.db, self.config["automation"], now=catchup_time, include_catchup=True))
                finally:
                    self.db.execute("ROLLBACK TO focused_review")
                    self.db.execute("RELEASE focused_review")
            self.assertEqual(3, run(catchup_time)["candidate_count"])
            self.assertEqual(3, run(catchup_time + timedelta(minutes=1))["candidate_count"])
            self.assertEqual("not_due", run(catchup_time + timedelta(minutes=2))["status"])
            self.assertEqual(5, batch_status(self.config, self.db, now=catchup_time)["reflect_queue"]["ready_tasks"])

            add_task(13)
            day_two = self.now + timedelta(days=1)
            self.assertEqual(3, run(day_two)["candidate_count"])
            self.assertIn("task-13", seen)
            self.assertEqual(3, run(day_two + timedelta(minutes=1))["candidate_count"])
            self.assertEqual(0, run(day_two + timedelta(minutes=2))["candidate_count"])
            self.assertEqual("not_due", run(day_two + timedelta(minutes=3))["status"])
            self.assertEqual(0, run(self.now + timedelta(days=2))["candidate_count"])

        self.assertEqual({f"task-{index}" for index in range(14)} | {"rule"}, set(seen))
        self.assertEqual(15, len(seen))
        self.assertEqual(0, batch_status(self.config, self.db, now=self.now + timedelta(days=2))[
            "reflect_queue"]["ready_tasks"])
        self.assertEqual(1, self.config["automation"]["interval_days"])
        self.assertEqual(7, self.config["automation"]["periodic_review"]["interval_days"])

    def test_daily_default_adapts_existing_weekly_schedule_but_keeps_explicit_week(self):
        from datetime import timedelta
        from scripts.learning_automation import parse_automation
        from scripts.learning_batch import _scope_hash

        run_batch(self.config, self.db, now=self.now, update=self.fail)
        raw = {"selection": "all", "automation": {"create": True, "reflect": True, "interval_days": 7}}
        weekly = {**self.config, "automation": parse_automation(raw)}
        raw["automation"].pop("interval_days")
        daily = {**weekly, "automation": parse_automation(raw), "default_reflect_interval": True}
        tomorrow = self.now + timedelta(days=1)
        self.assertFalse(due(self.db, weekly["automation"], now=tomorrow, include_catchup=True))
        self.assertEqual(_scope_hash(weekly), _scope_hash(daily))
        self.assertEqual("2026-01-02T00:00:00Z", batch_status(daily, self.db, now=tomorrow)["schedule"]["next_due_at"])
        self.assertEqual("2026-01-08T00:00:00Z",
                         self.db.execute("SELECT next_due_at FROM learning_automation_schedule").fetchone()[0])
        self.assertTrue(due(self.db, daily["automation"], now=tomorrow))

    def test_scheduled_reflect_compares_distinct_wordings_on_the_same_skill_version(self):
        from scripts.learning_tasks import _groups

        entries = [
            {"id": 1, "skill": "demo", "version": "a",
             "details": json.dumps({"prompt": "Locate delimiter offsets", "answer": "Three tabs."})},
            {"id": 2, "skill": "demo", "version": "b",
             "details": json.dumps({"prompt": "Inspect duplicate punctuation", "answer": "Two periods."})},
            {"id": 3, "skill": "demo", "version": "a",
             "details": json.dumps({"prompt": "Find separator positions", "answer": "Markers located."})},
        ]
        groups, waiting = _groups(entries, set(), None, recent_first=False)
        self.assertEqual([[1, 3], [2]], [[entry["id"] for entry in group] for group in groups])
        self.assertEqual(0, waiting)
        groups, _ = _groups(entries, {1}, None, recent_first=False)
        self.assertEqual([[2], [3]], [[entry["id"] for entry in group] for group in groups])


    def test_create_group_uses_one_verified_case_and_deduplicates_replays(self):
        self.db.execute("""CREATE TABLE observations(
            id INTEGER PRIMARY KEY, witness TEXT UNIQUE, harness TEXT, session TEXT, turn TEXT,
            kind TEXT, topic TEXT, skill TEXT, version TEXT, independent TEXT, excerpt TEXT, details TEXT
        )""")
        self.add_observation(session="s0", independent="family-0")
        self.add_observation(session="s1", independent="family-0")
        self.add_observation(topic="other", session="s0", independent="family-1", verified=False)
        calls = []

        def update(name, settings, rows, batch_id):
            calls.append((name, settings, [row["topic"] for row in rows], batch_id))
            return {"status": "candidate_created", "id": "candidate-1"}

        report = run_batch(self.config, self.db, update=update, now=self.now)
        self.assertEqual(1, len(calls))
        self.assertEqual("topic-a", calls[0][0])
        self.assertEqual(["topic-a"], calls[0][2])
        self.assertEqual("done", report["status"])
        self.assertEqual("candidate_created", report["items"][0]["result"]["status"])

    def test_configurable_limit_applies_to_distinct_candidates_in_one_scope(self):
        from scripts.learning_automation import parse_automation
        from scripts.learning_observations import SCHEMA

        self.db.executescript(SCHEMA)
        self.config["automation"] = parse_automation({
            "selection": "all", "automation": {"create": True, "max_candidates_per_batch": 6},
        })
        for index in range(7):
            self.add_observation(topic=f"topic-{index}", session="same-session", independent=f"case-{index}")
        self.add_observation(topic="topic-0", session="same-session", independent="another-case")
        calls = []

        def evaluate(name, settings, rows, batch_id):
            calls.append((name, len(rows)))
            return {"status": "qualified"}

        report = run_batch(self.config, self.db, update=evaluate, now=self.now)
        self.assertEqual(6, report["candidate_count"])
        self.assertEqual(("topic-0", 2), calls[0])
        self.assertEqual(6, len({name for name, _ in calls}))
        self.assertEqual(7, self.config["automation"]["interval_days"])

    def test_scheduled_creation_uses_scope_evaluation_defaults(self):
        from scripts.learning_automation import parse_automation
        from scripts.learning_observations import SCHEMA

        self.db.executescript(SCHEMA)
        self.config['automation'] = parse_automation({
            'selection': 'all', 'automation': {'create': True},
            'defaults': {'repeats': 3, 'timeout': 360, 'train': 'unused.json'},
        })
        self.add_observation(topic='new-skill', session='chat', independent='case')
        calls = []

        def evaluate(name, settings, rows, batch_id):
            calls.append((name, settings.get('repeats'), settings.get('timeout'), settings.get('train')))
            return {'status': 'qualified'}

        report = run_batch(self.config, self.db, update=evaluate, now=self.now)
        self.assertEqual(report['status'], 'done')
        self.assertEqual(calls, [('new-skill', 3, 360, None)])

    def test_scheduled_creation_is_kept_when_reflection_is_disabled(self):
        from scripts.learning_automation import parse_automation
        from scripts.learning_observations import SCHEMA

        self.db.executescript(SCHEMA)
        self.config['automation'] = parse_automation({
            'selection': 'all', 'automation': {'create': True, 'ab_before_apply': False},
        })
        self.add_observation(topic='new-skill', session='chat', independent='case')
        calls = []

        def evaluate(name, settings, rows, batch_id):
            calls.append((name, settings['automation_operation']))
            return {'status': 'qualified'}

        report = run_batch(self.config, self.db, update=evaluate, now=self.now)
        self.assertEqual(report['status'], 'done')
        self.assertEqual(calls, [('new-skill', 'create')])

    def test_scheduled_creation_remains_eligible_with_reflection_and_strict_policy(self):
        from scripts.learning_automation import parse_automation
        from scripts.learning_observations import SCHEMA

        self.db.executescript(SCHEMA)
        self.config['automation'] = parse_automation({
            'selection': 'all', 'automation': {'create': True, 'reflect': True, 'ab_before_apply': False},
        })
        self.add_observation(topic='new-skill', session='chat', independent='case')
        calls = []

        def evaluate(name, settings, rows, batch_id):
            calls.append((name, settings['automation_operation']))
            return {'status': 'qualified'}

        report = run_batch(self.config, self.db, update=evaluate, now=self.now)
        self.assertEqual(report['status'], 'done')
        self.assertEqual(calls, [('new-skill', 'create')])

    def test_ordinary_revision_does_not_preempt_checked_reflection_without_ab(self):
        from scripts.learning import SCHEMA as LEARNING_SCHEMA
        from scripts.learning_automation import parse_automation
        from scripts.learning_batch import _ensure_schema, _plan, _scope_hash
        from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA
        from scripts.utils import tree_hash

        self.db.executescript(LEARNING_SCHEMA)
        self.db.executescript(OBSERVATION_SCHEMA)
        self.config['selection'] = 'all'
        self.config['automation'] = parse_automation({
            'selection': 'all', 'automation': {'improve': True, 'reflect': True, 'auto_apply': True,
                                               'ab_before_apply': False, 'max_candidates_per_batch': 1,
                                               'harnesses': {'codex': {'model': 'offline-test-model'}}},
        })
        _ensure_schema(self.db)
        version = tree_hash(self.root / 'skills' / 'demo')
        self.db.execute(
            "INSERT INTO evidence(witness,skill,version,origin,harness,session,turn,independent,kind,note,reproducible) "
            "VALUES('e0','demo',?,'tool_check','codex','s0','t0','family0','failure','not working',1)",
            (version,),
        )
        self.db.execute(
            "INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,independent,excerpt,details) "
            "VALUES('w0','codex','s1','t1','correction','demo','demo',?,'family1',?,?)",
            (version, 'How to do it: Always preserve the owner label in the summary.',
             json.dumps({'prompt': 'Prepare the independent meeting action list.', 'answer': 'Done.',
                         'review_turn': 'review-1'})),
        )

        planned = _plan(self.config, self.db, self.config['automation'], _scope_hash(self.config))
        self.assertEqual(['reflect'], [item['operation'] for item in planned])

        for index, kind, family in ((1, 'correction', 'family0'), (2, 'success', 'family1')):
            details = {'prompt': f'Independent verified task {index}.',
                       'answer': 'The owner label is present.',
                       'check': {'text': 'owner label present', 'file': 'artifact.txt', 'value': 'Owner: Alice'}}
            if kind == 'correction':
                details['review_turn'] = 'review-session'
            self.db.execute(
                "INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,independent,excerpt,details) "
                "VALUES(?,?,?,? ,?, 'demo','demo',?,?,?,?)",
                (f'w{index}', 'codex', f's{index}', f't{index}', kind, version, family,
                 'How to do it: Always preserve the owner label in the summary.', json.dumps(details)),
            )

        session_ready = _plan(self.config, self.db, self.config['automation'], _scope_hash(self.config))
        self.assertEqual(['reflect'], [item['operation'] for item in session_ready])

    def test_reflection_holdouts_are_excluded_from_ordinary_creation_and_recovery(self):
        from hashlib import sha256
        from scripts.learning import SCHEMA as LEARNING_SCHEMA
        from scripts.learning_automation import parse_automation
        from scripts.learning_batch import _ensure_schema, _plan, _scope_hash
        from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA

        self.db.executescript(LEARNING_SCHEMA)
        self.db.executescript(OBSERVATION_SCHEMA)
        self.config['selection'] = 'all'
        self.config['automation'] = parse_automation({
            'selection': 'all', 'automation': {'create': True, 'reflect': True,
                                               'ab_before_apply': False, 'max_candidates_per_batch': 3},
        })
        prompt = 'Return the protected artifact label exactly.'
        snapshot = self.root / 'other-skill-holdout.json'
        payload = json.dumps({'evals': [{'id': 'protected-case', 'prompt': prompt}]}).encode()
        snapshot.write_bytes(payload)
        self.config['automation_inputs'] = {'cases': {'other-skill': {
            'holdout': {'path': snapshot.name, 'sha256': sha256(payload).hexdigest()},
        }}}

        def add_unbound(topic, session, independent, task):
            cursor = self.db.execute(
                "INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,independent,excerpt,details) "
                "VALUES(?, 'codex', ?, ?, 'success', ?, NULL, NULL, ?, 'confirmed', ?)",
                (f'w-{session}', session, f't-{session}', topic, independent,
                 json.dumps({'prompt': task, 'check': {'text': 'label present', 'file': 'out.txt',
                                                       'value': 'Owner: Alice'}})),
            )
            return cursor.lastrowid

        protected_id = add_unbound('protected-topic', 'protected', 'protected-family', prompt)
        unrelated_id = add_unbound('unrelated-topic', 'unrelated', 'unrelated-family',
                                   'Create an unrelated status report for the daily handoff.')
        _ensure_schema(self.db)
        planned = _plan(self.config, self.db, self.config['automation'], _scope_hash(self.config))
        self.assertEqual([('create', 'unrelated-topic')],
                         [(item['operation'], item['name']) for item in planned])
        self.assertEqual([unrelated_id], [row['id'] for row in planned[0]['rows']])

        from scripts.utils import tree_hash

        version = tree_hash(self.root / 'skills' / 'demo')
        training_prompt = 'Create an unrelated, verified training artifact.'
        protected_family = 'protected-bound-family'
        training_family = 'unrelated-bound-family'
        for index, kind, family, task in (
                (0, 'correction', protected_family, prompt),
                (1, 'correction', training_family, training_prompt),
                (2, 'success', 'unrelated-holdout-family', 'Create an unrelated verified result.')):
            details = {'prompt': task,
                       'check': {'text': 'label present', 'file': 'out.txt', 'value': 'Owner: Alice'}}
            self.db.execute(
                "INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,independent,excerpt,details) "
                "VALUES(?, 'codex', ?, ?, ?, 'demo', 'demo', ?, ?, 'confirmed', ?)",
                (f'bound-{index}', f'bound-session-{index}', f'bound-turn-{index}', kind,
                 version, family, json.dumps(details)),
            )
            if kind == 'correction':
                self.db.execute(
                    "INSERT INTO evidence(witness,skill,version,origin,harness,session,turn,independent,kind,note,reproducible) "
                    "VALUES(?,?,?,'tool_check','codex',?,?,?,'correction','reproduced',1)",
                    (f'bound-evidence-{index}', 'demo', version, f'bound-session-{index}',
                     f'bound-turn-{index}', family),
                )
        from scripts.learning_worker import _scheduled_session_inputs
        evidence_rows = self.db.execute(
            "SELECT * FROM evidence WHERE skill='demo' AND version=? AND consumed=0", (version,)
        ).fetchall()
        session_inputs = _scheduled_session_inputs(
            self.config, self.db, 'demo', version, evidence_rows,
        )
        self.assertIn(training_prompt, [case['prompt'] for case in session_inputs[0]])
        self.assertNotIn(prompt, [case['prompt'] for case in session_inputs[0]])

        # A durable batch from an older planner may still carry the protected row ID.
        stamp = '2026-01-01T00:00:00Z'
        self.db.execute(
            "INSERT INTO learning_batches(status,created_at,updated_at,report,manual_topic) VALUES('running',?,?, '{}',NULL)",
            (stamp, stamp),
        )
        batch_id = self.db.execute('SELECT last_insert_rowid()').fetchone()[0]
        self.db.execute(
            "INSERT INTO learning_batch_items(batch_id,ordinal,operation,name,topic,source_table,row_ids,scope_hash,status,updated_at) "
            "VALUES(?,0,'create','protected-topic','protected-topic','observations',?,?,'pending',?)",
            (batch_id, json.dumps([protected_id]), _scope_hash(self.config), stamp),
        )
        self.db.commit()
        calls = []
        recovered = run_batch(self.config, self.db, update=lambda *args: calls.append(args), now=self.now)
        self.assertEqual([], calls, 'recovery must reapply the approved holdout filter before model work')
        self.assertEqual('no_evidence', recovered['items'][0]['result']['status'])
        self.assertEqual(1, self.db.execute(
            'SELECT COUNT(*) FROM observations WHERE id=?', (protected_id,)
        ).fetchone()[0], 'holdout evidence stays in the journal')

        snapshot.write_text('{"evals": []}', encoding='utf-8')
        invalid_plan = _plan(self.config, self.db, self.config['automation'], _scope_hash(self.config))
        self.assertNotIn('create', [item['operation'] for item in invalid_plan])
        self.db.execute(
            "INSERT INTO learning_batches(status,created_at,updated_at,report,manual_topic) VALUES('running',?,?, '{}',NULL)",
            (stamp, stamp),
        )
        next_batch = self.db.execute('SELECT last_insert_rowid()').fetchone()[0]
        self.db.execute(
            "INSERT INTO learning_batch_items(batch_id,ordinal,operation,name,topic,source_table,row_ids,scope_hash,status,updated_at) "
            "VALUES(?,0,'create','protected-topic','protected-topic','observations',?,?,'pending',?)",
            (next_batch, json.dumps([protected_id]), _scope_hash(self.config), stamp),
        )
        self.db.commit()
        blocked = run_batch(self.config, self.db, update=lambda *args: calls.append(args), now=self.now)
        self.assertEqual([], calls)
        self.assertEqual('blocked', blocked['items'][0]['status'])

    def test_creation_blocks_optimizer_attempt_when_filtered_rows_change(self):
        from scripts.learning_batch import create_candidate
        from scripts.utils import write_json

        self.config['automation']['reflect'] = True
        attempt = self.state / 'batches' / '31' / 'new-skill'
        (attempt / 'optimizer').mkdir(parents=True)
        write_json(attempt / 'creation-input.json', {'schema_version': 1, 'row_ids': [4, 5]})
        write_json(attempt / 'optimizer' / 'run.json', {'status': 'completed'})
        (attempt / 'optimizer' / 'response.txt').write_text(
            json.dumps({'skill_md': 'contaminated response'}), encoding='utf-8')
        self.config['automation']['harnesses'] = {'codex': {'model': 'offline-test-model'}}

        with patch('scripts.runtime.run_model') as run_model:
            result = create_candidate(
                self.config, self.db, 'new-skill', {'harnesses': self.config['automation']['harnesses']},
                [{'id': 5}], 31,
            )

        self.assertEqual('blocked', result['status'])
        self.assertIn('inputs changed', result['reason'])
        run_model.assert_not_called()

    def test_published_creation_intent_recovers_after_filtered_rows_change(self):
        import shutil
        from scripts.learning import SCHEMA as LEARNING_SCHEMA
        from scripts.learning_batch import create_candidate
        from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA
        from scripts.learning_promotion import write_recovery_record
        from scripts.learning_candidates import stage_candidate
        from scripts.utils import write_json

        self.db.executescript(LEARNING_SCHEMA)
        self.db.executescript(OBSERVATION_SCHEMA)
        content = self.root / 'draft-content'
        content.mkdir()
        (content / 'SKILL.md').write_text(
            '---\nname: recovered-skill\ndescription: Recover this skill.\n---\n\nUse the checked workflow.\n',
            encoding='utf-8')
        candidate = stage_candidate(content_path=content, state_dir=self.state,
                                    project_root=self.root, name='recovered-skill',
                                    candidate_id='auto-32-test')
        target = Path(candidate['target_path'])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(candidate['candidate_path'], target)
        candidate_path = self.state / 'candidates' / candidate['id'] / 'candidate.json'
        record = json.loads(candidate_path.read_text(encoding='utf-8'))
        record['status'] = 'applied_verified'
        candidate_path.write_text(json.dumps(record), encoding='utf-8')

        attempt = self.state / 'batches' / '32' / 'recovered-skill'
        attempt.mkdir(parents=True)
        write_json(attempt / 'creation-input.json', {'schema_version': 1, 'row_ids': [9]})
        protected = {'id': 'protected', 'group': 'family-9', 'protect': True,
                     'checks': [{'text': 'checked output'}]}
        write_recovery_record(attempt / 'publication-intent.json', {
            'schema_version': 1, 'candidate_id': candidate['id'],
            'candidate_hash': candidate['candidate_hash'], 'passed_ab': True,
            'protected_cases': [protected],
        })

        with patch('scripts.runtime.run_model') as run_model:
            result = create_candidate(self.config, self.db, 'recovered-skill', {}, [], 32)

        self.assertEqual('applied', result['status'])
        self.assertTrue(result['recovered'])
        self.assertEqual(1, self.db.execute(
            'SELECT COUNT(*) FROM protected_session_cases WHERE skill=? AND version=?',
            ('recovered-skill', candidate['candidate_hash']),
        ).fetchone()[0])
        run_model.assert_not_called()

    def test_empty_filtered_creation_rows_still_reach_durable_intent_recovery(self):
        from scripts.learning_batch import _ensure_schema, _scope_hash
        from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA

        self.config['automation']['reflect'] = True
        self.db.executescript(OBSERVATION_SCHEMA)
        self.add_observation(topic='protected-topic', session='protected', independent='protected-family')
        _ensure_schema(self.db)
        stamp = '2026-01-01T00:00:00Z'
        self.db.execute(
            "INSERT INTO learning_batches(status,created_at,updated_at,report,manual_topic) VALUES('running',?,?, '{}',NULL)",
            (stamp, stamp),
        )
        batch_id = self.db.execute('SELECT last_insert_rowid()').fetchone()[0]
        row_id = self.db.execute('SELECT id FROM observations').fetchone()[0]
        self.db.execute(
            "INSERT INTO learning_batch_items(batch_id,ordinal,operation,name,topic,source_table,row_ids,scope_hash,status,updated_at) "
            "VALUES(?,0,'create','protected-topic','protected-topic','observations',?,?,'pending',?)",
            (batch_id, json.dumps([row_id]), _scope_hash(self.config), stamp),
        )
        attempt = self.state / 'batches' / str(batch_id) / 'protected-topic'
        attempt.mkdir(parents=True)
        (attempt / 'publication-intent.json').write_text('{}', encoding='utf-8')
        calls = []

        with patch('scripts.learning_batch._filter_reflection_holdout', return_value=[]):
            report = run_batch(self.config, self.db,
                               update=lambda name, settings, rows, current: calls.append((name, rows)) or {'status': 'applied'},
                               now=self.now)

        self.assertEqual([('protected-topic', [])], calls)
        self.assertEqual('applied', report['items'][0]['result']['status'])

    def test_existing_topic_is_reported_and_never_reaches_model_callback(self):
        self.db.execute("""CREATE TABLE observations(
            id INTEGER PRIMARY KEY, witness TEXT UNIQUE, harness TEXT, session TEXT, turn TEXT,
            kind TEXT, topic TEXT, skill TEXT, version TEXT, independent TEXT, excerpt TEXT, details TEXT
        )""")
        for index in range(3):
            self.add_observation(topic="quarterly-invoice", session=f"s{index}", independent=f"family-{index}")
        self.config["skills"]["quarterly-invoice"] = {"source": "skills/demo"}
        calls = []
        report = run_batch(self.config, self.db, update=lambda *args: calls.append(args), now=self.now)
        self.assertEqual([], calls)
        self.assertEqual("ambiguous_existing_skill", report["items"][0]["result"]["status"])

    def test_awaiting_checks_retries_only_after_approval_scope_changes(self):
        self.db.execute("""CREATE TABLE observations(
            id INTEGER PRIMARY KEY, witness TEXT UNIQUE, harness TEXT, session TEXT, turn TEXT,
            kind TEXT, topic TEXT, skill TEXT, version TEXT, independent TEXT, excerpt TEXT, details TEXT
        )""")
        for index in range(3):
            self.add_observation(topic="new-topic", session=f"s{index}", independent=f"family-{index}")
        calls = []

        def waiting(*args):
            calls.append(args)
            return {"status": "awaiting_checks"}

        first = run_batch(self.config, self.db, update=waiting, now=self.now)
        self.assertEqual("awaiting_checks", first["status"])
        second = run_batch(self.config, self.db, update=waiting, now=self.now.replace(day=9))
        self.assertEqual(1, len(calls))
        self.assertEqual(0, second["candidate_count"])
        self.config["automation_inputs"] = {"cases": {"new-topic": {"train": "approved"}}}
        third = run_batch(self.config, self.db, update=waiting, now=self.now.replace(day=17))
        self.assertEqual(2, len(calls))
        self.assertEqual("awaiting_checks", third["status"])

    def test_unavailable_opencode_defers_only_its_item_and_resumes_once(self):
        from scripts.learning_dispatch import automatic
        from scripts.learning_observations import SCHEMA
        from scripts.scheduler_opencode import require_runner

        self.db.executescript(SCHEMA)
        for name in ('opencode', 'codex', 'hermes'):
            self.add_observation(topic=name, session=name, independent=name)
        completed = []

        def update(name, settings, rows, batch_id):
            require_runner((name,))
            completed.append((name, batch_id))
            return {'status': 'staged'}

        with automatic(self.config, self.db, background=True):
            with patch('scripts.scheduler_opencode.snapshot_command', side_effect=RuntimeError) as missing:
                first = run_batch(self.config, self.db, update=update, now=self.now)
                self.assertEqual('opencode_unavailable', first['status'])
                self.assertIn('Node.js 22', first['reason'])
                self.assertEqual(['pending', 'done', 'done'], [i['status'] for i in first['items']])
                missing.assert_called_once()
                batch = first['batch_id']
                self.assertEqual(completed, [('codex', batch), ('hermes', batch)])
                self.assertIsNone(self.db.execute(
                    'SELECT last_completed_at FROM learning_automation_schedule').fetchone()[0])
                ready_before_interval = due(self.db, self.config['automation'], now=self.now)
                self.add_observation(topic='later', session='later', independent='later')
                later = self.now.replace(day=9)
                other = run_batch(self.config, self.db, update=update, now=later)
                self.assertEqual('done', other['status'])
                self.assertFalse(ready_before_interval)
                self.assertEqual(1, len(other['items']))
                self.assertNotEqual(batch, other['batch_id'])
            second = run_batch(self.config, self.db, update=update, now=later)
            self.assertEqual(('done', batch), (second['status'], second['batch_id']))
            self.assertEqual('not_due', run_batch(self.config, self.db, update=update, now=later)['status'])
        self.assertEqual(completed, [('codex', batch), ('hermes', batch),
                                     ('later', other['batch_id']), ('opencode', batch)])

    def test_resume_reuses_durable_rows_and_completed_items_are_not_repeated(self):
        self.db.execute("""CREATE TABLE observations(
            id INTEGER PRIMARY KEY, witness TEXT UNIQUE, harness TEXT, session TEXT, turn TEXT,
            kind TEXT, topic TEXT, skill TEXT, version TEXT, independent TEXT, excerpt TEXT, details TEXT
        )""")
        for index in range(3):
            self.add_observation(session=f"s{index}", independent=f"family-{index}")
        calls = []

        def interrupt(name, settings, rows, batch_id):
            calls.append(name)
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            run_batch(self.config, self.db, update=interrupt, now=self.now)
        self.assertTrue(due(self.db, self.config["automation"], now=self.now))
        report = run_batch(self.config, self.db, update=lambda *args: {"status": "staged"}, now=self.now)
        self.assertEqual("done", report["status"])
        self.assertEqual(1, len(calls))
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM learning_batches").fetchone()[0])
        import json
        self.assertEqual(3, len(json.loads(self.db.execute("SELECT row_ids FROM learning_batch_items").fetchone()[0])))

    def test_resume_skips_items_outside_the_current_approval(self):
        from scripts.learning_observations import SCHEMA

        self.db.executescript(SCHEMA)
        self.add_observation(session="s0", independent="family-0")

        def interrupt(*args):
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            run_batch(self.config, self.db, update=interrupt, now=self.now)
        # Exercise an updated approval and a disabled operation separately.
        for current in ({**self.config, "automation_inputs": {"cases": {}}},
                        {**self.config, "automation": {**self.config["automation"], "create": False}}):
            with self.subTest(automation=current["automation"], inputs=current.get("automation_inputs")):
                self.db.execute("UPDATE learning_batches SET status='running'")
                self.db.execute("UPDATE learning_batch_items SET status='running'")
                self.db.commit()
                with patch("scripts.learning_batch._rows_for_item") as read:
                    report = run_batch(current, self.db, update=lambda *args: self.fail("stale model work"), now=self.now)
                read.assert_not_called()
                self.assertEqual("done", report["status"])
                self.assertEqual("approval_changed", report["items"][0]["result"]["status"])

    def test_improve_uses_only_unconsumed_current_version_evidence(self):
        version = "approved-hash"
        self.db.execute("""CREATE TABLE evidence(
            id INTEGER PRIMARY KEY, witness TEXT UNIQUE, skill TEXT, version TEXT, origin TEXT,
            harness TEXT, session TEXT, turn TEXT, independent TEXT, case_id TEXT, kind TEXT,
            note TEXT, reproducible INTEGER DEFAULT 0, consumed INTEGER DEFAULT 0
        )""")
        self.db.execute(
                "INSERT INTO evidence(witness,skill,version,origin,harness,session,turn,independent,kind,note,reproducible) "
                "VALUES(?,?,?,'tool_check','codex',?,?,?,'failure','not working',1)",
                ("w0", "demo", version, "s0", "t0", "family0"),
            )
        self.db.execute("INSERT INTO evidence(witness,skill,version,origin,harness,session,turn,independent,kind,note,consumed) VALUES('old','demo',?,'session','codex','old','old','old','failure','old',1)", (version,))
        seen = []
        with patch("scripts.learning_batch.tree_hash", return_value=version):
            report = run_batch(self.config, self.db, update=lambda name, settings, rows, batch_id: seen.extend(rows) or {"status": "staged"}, now=self.now)
        self.assertEqual("done", report["status"])
        self.assertEqual(1, len(seen))
        self.assertTrue(all(row["version"] == version for row in seen))

    def test_blocked_improvement_recovers_optimizer_usage_from_checkpoint_revision(self):
        from scripts.learning import SCHEMA
        from scripts.utils import write_json

        self.db.executescript(SCHEMA)
        version = "approved-hash"
        self.config["automation"] = {**self.config["automation"], "create": False, "improve": True}
        self.db.execute(
            "INSERT INTO evidence(witness,skill,version,origin,harness,session,turn,independent,kind,note,reproducible) "
            "VALUES('e0','demo',?,'tool_check','codex','s0','t0','family0','failure','not working',1)",
            (version,),
        )

        def interrupted_revision(name, settings, rows, batch_id):
            witness = f"automation:{batch_id}:{name}"
            self.db.execute("INSERT INTO checkpoints(witness,status) VALUES(?,'done')", (witness,))
            checkpoint = self.db.execute("SELECT id FROM checkpoints WHERE witness=?", (witness,)).fetchone()["id"]
            attempt = self.state / "revisions" / str(checkpoint) / name
            self.db.execute(
                "INSERT INTO revisions(checkpoint,skill,version,status,path) VALUES(?,?,?,'running',?)",
                (checkpoint, name, version, str(attempt)),
            )
            write_json(attempt / "optimizer/run.json", {"harness": "codex", "status": "completed"})
            write_json(attempt / "optimizer/usage.json", {"executor": {"total_tokens": 123}})
            raise RuntimeError("worker interrupted after optimizer usage was persisted")

        with patch("scripts.learning_batch.tree_hash", return_value=version):
            report = run_batch(self.config, self.db, update=interrupted_revision, now=self.now)

        self.assertEqual("blocked", report["status"])
        self.assertEqual("blocked", report["items"][0]["status"])
        self.assertIsNone(report["items"][0]["result"])
        self.assertEqual(1, report["resources"]["summary"]["model_runs"])
        self.assertEqual(123, report["resources"]["summary"]["tokens"]["total"])
        self.assertEqual(0, report["resources"]["summary"]["failed_runs"])

    def test_draft_hides_holdout_from_optimizer_and_failed_check_never_applies(self):
        from scripts.learning_batch import create_candidate

        self.db.executescript(JOURNAL_SCHEMA)
        self.db.execute("""CREATE TABLE observations(
            id INTEGER PRIMARY KEY, witness TEXT UNIQUE, harness TEXT, session TEXT, turn TEXT,
            kind TEXT, topic TEXT, skill TEXT, version TEXT, independent TEXT, excerpt TEXT,
            case_id TEXT, details TEXT
        )""")
        for index in range(3):
            self.db.execute(
                "INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,independent,excerpt,details) "
                "VALUES(?, 'codex', ?, ?, 'success', 'draft-demo', NULL, NULL, ?, ?, ?) ",
                (f"obs-{index}", f"session-{index}", f"turn-{index}", f"family-{index}",
                 f"confirmed-{index}", json.dumps({
                     "prompt": f"TASK-{index}: produce a small verified file",
                     "check": {"type": "contains", "text": "The output contains the user-confirmed literal",
                               "file": f"out-{index}.txt", "value": f"ok-{index}"},
                 })),
            )
        rows = self.db.execute("SELECT * FROM observations ORDER BY id").fetchall()
        self.config["automation"] = {**self.config["automation"], "auto_apply": True,
                                      "harnesses": {"codex": {"model": "codex-test"}}}
        settings = {"automation_operation": "create", "automation_topic": "draft-demo",
                    "harnesses": self.config["automation"]["harnesses"]}
        captured = []

        def fake_model(prompt, output, model, **kwargs):
            captured.append(prompt)
            output.mkdir(parents=True)
            (output / "response.txt").write_text(json.dumps({
                "skill_md": "---\nname: draft-demo\ndescription: Create the requested verified file.\n---\n# Steps\n"
            }), encoding="utf-8")
            return {"status": "completed"}

        failed_verification = {
            "trusted_pass": False,
            "reason": "candidate_did_not_pass_ab_no_regression_gate",
            "candidate": {"verification": {"quality_evidence": {"improved": []}}},
        }
        with (patch("scripts.runtime.run_model", side_effect=fake_model),
              patch("scripts.learning_candidates.verify_candidate", return_value=failed_verification),
              patch("scripts.learning_candidates.apply_candidate") as apply):
            result = create_candidate(self.config, self.db, "draft-demo", settings, rows, 9)
        self.assertEqual("blocked", result["status"])
        self.assertEqual(1, len(captured))
        self.assertIn("TASK-0", captured[0])
        self.assertIn("TASK-1", captured[0])
        self.assertNotIn("TASK-2", captured[0])
        apply.assert_not_called()

    def test_creation_checks_anonymous_variants_and_the_original_after_quality(self):
        from scripts.learning_batch import create_candidate
        from scripts.learning_observations import declared_check

        self.db.executescript(JOURNAL_SCHEMA)
        self.config['automation'].update(ab_before_apply=True, auto_apply=False)
        settings = {'harnesses': {'codex': {'model': 'stand-in'}}}
        check = declared_check('[skillcraft-check:{"file":"team.csv","contains":"PrivateColumn"}]')
        rows = [{'id': i, 'kind': 'success', 'case_id': None, 'independent': f'family-{i}',
                 'harness': 'codex', 'session': f'session-{i}', 'turn': 'task',
                 'excerpt': 'Confirmed', 'details': json.dumps({
                     'prompt': f'Create team.csv from the meeting notes: {owner} agreed to call.',
                     'check': check})} for i, owner in enumerate(('OwnerTrain', 'OwnerHoldout'), 1)]

        def draft(prompt, out, _model, **kwargs):
            self.assertIn('OwnerTrain', prompt)
            self.assertNotIn('OwnerHoldout', prompt)
            self.assertNotIn('The editor will', prompt)
            out.mkdir()
            (out / 'response.txt').write_text(json.dumps({
                'skill_md': '---\nname: team\ndescription: Make meeting action lists.\n---\n# Steps\n'}))
            return {'status': 'completed'}

        def verify(*, evals, workspace, **kwargs):
            cases = json.loads(evals.read_text())['evals']
            self.assertEqual(len(cases), 2)
            self.assertIn('OwnerHoldout', cases[1]['prompt'])
            self.assertEqual([check], cases[1]['checks'])
            workspace.mkdir()
            (workspace / 'benchmark.json').write_text('{}')
            quality = {'improved': [{'case_id': 'session-2'}]}
            return {'trusted_pass': True, 'candidate': {'verification': {'quality_evidence': quality}}}

        def trigger(_skill, evals, workspace, _model, **kwargs):
            content = evals.read_text()
            probes = json.loads(content)['evals']
            self.assertEqual([True, True, False], [row['should_trigger'] for row in probes])
            self.assertEqual(1, len({row['group'] for row in probes}))
            self.assertIn('OwnerHoldout', probes[0]['prompt'])
            self.assertTrue(all('meeting notes' in row['prompt'] for row in probes))
            self.assertEqual(1, kwargs['repeats'])
            for marker in ('OwnerTrain', 'OwnerHoldout', 'PrivateColumn', 'team.csv', 'family-', 'glossary'):
                self.assertNotIn(marker, json.dumps(probes[1:]))
            workspace.mkdir()
            (workspace / 'report.html').write_text('checked')
            return {'summary': dict(controlled=True, errors=0, tp=2, tn=0, fp=1, fn=0, valid=3)}

        matrix = {(f'session-{i}', 'check'): {'with_skill': [True]} for i in (1, 2)}
        with (patch('scripts.runtime.run_model', side_effect=draft),
              patch('scripts.learning_candidates.verify_candidate', side_effect=verify),
              patch('scripts.learning_candidates._check_matrix', return_value=(matrix, None)),
              patch('scripts.run_eval.run_eval', side_effect=trigger) as evaluate,
              patch('scripts.learning_batch.publish_creation') as publish):
            result = create_candidate(self.config, self.db, 'team', settings, rows, 1)
        evaluate.assert_called_once()
        publish.assert_not_called()
        self.assertEqual('failed', result['trigger_validation'])
        self.assertEqual('blocked', result['status'])

    def test_false_trigger_keeps_quality_evidence_and_blocks_publication(self):
        self.check_creation_triggers(lost_node=False)

    def test_node_loss_during_triggers_does_not_restart_two_completed_comparisons(self):
        self.check_creation_triggers(lost_node=True)

    def check_creation_triggers(self, *, lost_node):
        from scripts.learning_batch import create_candidate
        from scripts.learning_dispatch import Deferred

        self.db.executescript(JOURNAL_SCHEMA)
        self.config["automation"]["auto_apply"] = True
        settings = {"harnesses": {"opencode": {"model": "provider/test"}}}
        if lost_node:
            settings['harnesses'] = {'codex': {'model': 'test'}, **settings['harnesses']}
        train = {"id": "train", "prompt": "Create a receipt for order 14."}
        negative = ["Define a receipt without creating one.", "Explain the difference between an invoice and a receipt."]
        holdout = {"id": "holdout", "prompt": "Create a receipt for order 21.",
                   "trigger_negatives": [*negative, negative[0]]}
        observations = [{"id": 1, "case_id": "train", "independent": "training",
                         "harness": "codex", "session": "receipt", "turn": "task",
                         "kind": "success", "excerpt": "Verified receipt",
                         "details": json.dumps({"prompt": train["prompt"]})}]
        counts = {"tp": 3, "fp": 1, "tn": 5, "fn": 0, "valid": 9, "errors": 0}
        quality = {"improved": [{"case_id": "holdout"}]}

        def draft(_prompt, output, _model, **_kwargs):
            output.mkdir()
            (output / "response.txt").write_text(json.dumps({
                "skill_md": "---\nname: receipt\ndescription: Create order receipts.\n---\n# Steps\n",
            }), encoding="utf-8")
            return {"status": "completed"}

        def trigger(_skill, evals, workspace, _model, **kwargs):
            if lost_node:
                raise Deferred('opencode_unavailable')
            probes = json.loads(evals.read_text(encoding="utf-8"))["evals"]
            self.assertEqual([(holdout["prompt"], True), *((prompt, False) for prompt in negative)],
                             [(case["prompt"], case["should_trigger"]) for case in probes])
            self.assertNotIn("trigger_negatives", probes[0])
            self.assertEqual(3, kwargs["repeats"])
            workspace.mkdir()
            (workspace / "report.html").write_text("<p>Trigger results</p>", encoding="utf-8")
            return {"summary": {**counts, "controlled": True}}

        def verify(*, workspace, **kwargs):
            workspace.mkdir()
            (workspace / 'benchmark.json').write_text('{}')
            return {"trusted_pass": True, "candidate": {"verification": {"quality_evidence": quality}}}

        with (patch("scripts.learning_observations.derived_cases", return_value=([train], [holdout])),
              patch("scripts.runtime.run_model", side_effect=draft),
              patch("scripts.learning_candidates.verify_candidate", side_effect=verify),
              patch("scripts.learning_candidates._check_matrix", return_value=(
                  {("holdout", "receipt"): {"with_skill": [True]}}, None)),
              patch("scripts.run_eval.run_eval", side_effect=trigger),
              patch("scripts.learning_batch.publish_creation") as publish):
            result = create_candidate(self.config, self.db, "receipt", settings, observations, 1)

        publish.assert_not_called()
        if lost_node:
            self.assertEqual('awaiting_checks', result['status'])
            self.assertEqual(2, len(list(Path(result['workspace']).glob('verification-*/benchmark.json'))))
            return
        self.assertEqual("blocked", result["status"])
        self.assertEqual("failed", result["trigger_validation"])
        self.assertEqual("opencode", result["trigger_harness"])
        self.assertEqual(counts, result["trigger_counts"])
        self.assertEqual(quality, result["verification_results"][0]["quality_evidence"])

    def test_creation_rechecks_consent_after_the_optimizer(self):
        self.check_creation_interruption('consent')

    def test_creation_does_not_repeat_an_issued_opencode_comparison(self):
        self.check_creation_interruption('issued')

    def check_creation_interruption(self, interruption):
        from scripts.learning_dispatch import Deferred, start_preparation
        from scripts.learning_batch import create_candidate
        from scripts.learning_observations import SCHEMA

        self.db.executescript(JOURNAL_SCHEMA + SCHEMA)
        self.config['automation']['harnesses'] = ({'opencode': {'model': 'fixture/offline'}}
                                                   if interruption == 'issued' else {'codex': {'model': 'test'}})
        self.config['automation']['auto_apply'] = True
        current = self.config
        for index in range(2):
            case = {'prompt': f'Produce fixture {index}',
                    'check': {'type': 'contains', 'text': 'Check a label', 'file': 'out.txt', 'value': str(index)}}
            self.db.execute(
                "INSERT INTO observations(witness,harness,session,turn,kind,topic,independent,excerpt,details) "
                "VALUES(?,'codex','session',?,'success','draft-demo',?,'Confirmed',?)",
                (f'w{index}', f't{index}', f'case-{index}', json.dumps(case)),
            )

        def generate(_prompt, output, _model, **_kwargs):
            nonlocal current
            output.mkdir(parents=True)
            (output / 'response.txt').write_text(json.dumps({
                'skill_md': '---\nname: draft-demo\ndescription: Create the fixture.\n---\n\nCheck the label.\n',
            }))
            if interruption == 'consent':
                current = None
            return {'status': 'completed'}

        def lost_node(*, workspace, **kwargs):
            folder = workspace / 'pilot/case/with_skill'
            start_preparation(folder, 'b' * 32)
            (folder / 'request.pending.json').replace(folder / 'request.json')
            raise Deferred('opencode_unavailable')

        with (patch('scripts.runtime.run_model', side_effect=generate) as optimizer,
              patch('scripts.learning_candidates.verify_candidate', side_effect=lost_node) as verify,
              patch('scripts.learning_batch.publish_creation') as publish):
            def batch(now):
                return run_batch(self.config, self.db, reload_config=lambda: current, now=now,
                                 update=lambda *args: create_candidate(self.config, self.db, *args))
            report = batch(self.now)
            if interruption == 'issued':
                self.assertEqual([], batch(self.now.replace(day=9))['items'])
        optimizer.assert_called_once()
        publish.assert_not_called()
        if interruption == 'consent':
            verify.assert_not_called()
            self.assertEqual('blocked', report['status'])
            self.assertIn('approval changed', report['items'][0]['error'])
        else:
            verify.assert_called_once()
            self.assertEqual('awaiting_checks', report['status'])
            result = report['items'][0]['result']['candidate']
            self.assertIn('OpenCode', result['reason'])
            self.assertEqual(1, len(list(Path(result['workspace']).rglob('request.json'))))

    def test_model_launch_rechecks_consent_after_local_preparation(self):
        from scripts.runtime import model_consent, run_model

        allowed = True

        def check():
            if not allowed:
                raise PermissionError('Learning approval changed')

        def prepare(*_args):
            nonlocal allowed
            allowed = False
            return {}

        with (model_consent(check),
              patch.dict('os.environ', {'SKILLCRAFT_TEMP': str(self.root / 'runtime')}),
              patch('scripts.preparation.prepare_fixture', side_effect=prepare),
              patch('scripts.runtime.subprocess.run'),
              patch('scripts.runtime.subprocess.Popen') as launch):
            with self.assertRaisesRegex(PermissionError, 'Learning approval changed'):
                run_model('Synthetic fixture', self.root / 'run', 'test', harness='codex')
        launch.assert_not_called()

    def test_creation_recovery_reuses_only_the_exact_verified_evaluation(self):
        from scripts.learning_batch import resume_verified_creation
        from scripts.utils import digest, write_json

        attempt = self.state.resolve() / "batches/1/demo"
        workspace = attempt / "verification-codex-1"
        workspace.mkdir(parents=True)
        report_path = workspace / "benchmark.json"
        review = workspace / "review.html"
        review.write_text("<html></html>")
        cases = [{"id": "approved", "prompt": "Return the assigned label."}]
        report = {"metadata": {"harness": "codex", "model": "test", "repeats": 3,
                               "timeout_seconds": 180, "evals": cases}}
        write_json(report_path, report)
        proof = {"improved": True}
        candidate = {
            "candidate_eval_hash": "eval-hash", "candidate_hash": "publish-hash",
            "verification": {
                "trusted_pass": True, "workspace": str(workspace), "report": str(report_path),
                "review": str(review), "report_hash": digest(report_path),
                "candidate_hash": "publish-hash", "quality_evidence": proof,
            },
        }
        with patch("scripts.learning_candidates._trusted_pass", return_value=(True, "passed", proof)):
            restored = resume_verified_creation(candidate, attempt, cases, "codex", "test", {}, {})
            self.assertIsNotNone(restored)
            self.assertIsNone(resume_verified_creation(candidate, attempt, [], "codex", "test", {}, {}))
            write_json(report_path, {**report, "extra": "modified"})
            self.assertIsNone(resume_verified_creation(candidate, attempt, cases, "codex", "test", {}, {}))

    def test_single_confirmed_case_stages_without_an_automatic_publication(self):
        from scripts.learning_batch import create_candidate
        from scripts.learning_observations import SCHEMA

        self.db.executescript(SCHEMA)
        self.db.execute(
            "INSERT INTO observations(witness,harness,session,turn,kind,topic,independent,excerpt,details) "
            "VALUES ('w','codex','only-session','one','success','draft-demo','case-one','verified',?)",
            (json.dumps({"prompt": "Create a small output.",
                         "check": {"type": "contains", "text": "Contains a label", "file": "out.txt", "value": "demo"}}),),
        )
        rows = self.db.execute("SELECT * FROM observations").fetchall()
        settings = {"automation_topic": "draft-demo", "harnesses": {"codex": {"model": "test"}}}
        self.config["automation"]["auto_apply"] = True

        def generate(_prompt, output, _model, **_kwargs):
            output.mkdir()
            (output / "response.txt").write_text(json.dumps({
                "skill_md": "---\nname: draft-demo\ndescription: Create the requested file.\n---\n# Steps\n",
            }))
            return {"status": "completed"}

        with (patch("scripts.runtime.run_model", side_effect=generate),
              patch("scripts.learning_candidates.verify_candidate") as verify,
              patch("scripts.learning_batch.publish_creation") as publish):
            result = create_candidate(self.config, self.db, "draft-demo", settings, rows, 1)
        self.assertEqual("awaiting_checks", result["status"])
        self.assertEqual("staged", result["candidate"]["status"])
        self.assertTrue((Path(result["candidate"]["candidate_path"]) / "SKILL.md").is_file())
        verify.assert_not_called()
        publish.assert_not_called()

    def test_one_week_batches_the_same_eligible_updates(self):
        from scripts.learning_observations import SCHEMA
        from scripts.utils import write_json

        def executions(interval):
            with closing(sqlite3.connect(":memory:")) as journal:
                journal.row_factory = sqlite3.Row
                journal.executescript(SCHEMA)
                policy = {**self.config, "state": self.state / str(interval),
                          "automation": {"create": True, "interval_days": interval}}
                seen = []

                def evaluate(name, settings, rows, batch_id):
                    seen.append(len(rows))
                    attempt = policy["state"] / "batches" / str(batch_id) / name
                    for folder, tokens in (("optimizer", 30),
                                           ("verification-codex-1/pilot/eval-demo/with_skill/run-001", 10),
                                           ("verification-codex-1/eval-demo/with_skill/run-001", 40),
                                           ("verification-codex-1/eval-demo/with_skill/run-001/judge", 12),
                                           ("trigger-codex/eval-positive/natural/run-001", 8)):
                        write_json(attempt / folder / "usage.json", {"executor": {"total_tokens": tokens}})
                    return {"status": "qualified"}

                empty = run_batch(policy, journal, update=evaluate, now=self.now)
                self.assertEqual(0, empty["resources"]["summary"]["model_runs"])
                tokens = runs = 0
                for day, latest in ((2, 3), (3, 4), (4, 5), (8, 5)):
                    for index in range(latest):
                        journal.execute(
                            "INSERT OR IGNORE INTO observations(witness,harness,session,turn,kind,topic,"
                            "independent,excerpt,details) VALUES(?, 'codex', ?, ?, 'success', 'meeting-actions', ?, '', ?)",
                            (f"w{index}", "same-session", f"t{index}", f"case{index}",
                             json.dumps({"check": {"file": "artifact.txt"}})),
                        )
                    current = run_batch(policy, journal, update=evaluate, now=self.now.replace(day=day))
                    if summary := current.get("resources", {}).get("summary"):
                        runs += summary["model_runs"]
                        tokens += summary["tokens"]["total"]
                return seen, runs, tokens

        self.assertEqual(executions(1), ([3, 4, 5], 15, 300))
        self.assertEqual(executions(7), ([5], 5, 100))

    def test_publication_requires_every_catalog_and_uses_model_references(self):
        from scripts.learning_batch import publish_creation
        from scripts.utils import tree_hash

        target = self.root / "skills/demo"
        config = {**self.config, "fingerprint": "enrolled", "automation_inputs": {"cases": {}, "binary": None}}
        config["automation"] = {**config["automation"], "auto_apply": True}
        harnesses = {"codex": {"model": "codex-model"}, "opencode": {"model": "openai/opencode-model"}}
        observations = []

        def native_probe(root, harness, models):
            self.assertEqual(root, self.root)
            self.assertEqual(models, {harness: harnesses[harness]["model"]})
            def probe(path, **options):
                observations.append((options["harness"], path))
                return {"harness": harness, "path": str(path.resolve()), "hash": tree_hash(path)}
            return probe

        def application(**options):
            catalog = options["catalog_probe"](target, harness=options["harness"])
            self.assertEqual(len(catalog["native_probes"]), 2)
            return {"status": "applied_verified"}

        with (patch("scripts.learning.config_for", return_value=config),
              patch("scripts.learning_automation.automation_approval", return_value=config["automation_inputs"]),
              patch("scripts.learning_candidates.native_catalog_probe", side_effect=native_probe),
              patch("scripts.learning_candidates.apply_candidate", side_effect=application)):
            result = publish_creation(config, {"id": "test"}, harnesses, [])
        self.assertEqual(result["status"], "applied_verified")
        self.assertEqual(observations, [("codex", target), ("opencode", target)])


if __name__ == "__main__":
    unittest.main()
