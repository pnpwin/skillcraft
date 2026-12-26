import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_home
from scripts.utils import write_json


class HomeLearningTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = directory / 'home'
        self.project = self.home / 'work' / 'workspace'
        self.source = self.home / '.agents/skills/report-labels'
        self.source.mkdir(parents=True)
        (self.source / 'SKILL.md').write_text('---\nname: report-labels\ndescription: Report labels consistently.\n---\n\nReport each label.\n')
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.dict(os.environ, {learning.INTERNAL: '0'}))
        self.wake = self.enterContext(patch.object(learning, 'wake'))
        for root, scope in ((self.home, 'home'), (self.project, 'project')):
            write_json(root / learning.CONFIG, {
                'schema_version': 1, 'selection': 'all', 'enabled': True, 'scope': scope,
                'defaults': {'editable': ['SKILL.md', 'references/*', 'scripts/*']},
                'automation': {'reflect': True, 'improve': True, 'auto_apply': True,
                               'ab_before_apply': False, 'harnesses': {'codex': {'model': 'gpt-test'}}},
            })
            self.assertEqual(learning.main(['enable', str(root)]), 0)

    def home_rows(self):
        with learning.connection(learning.config_for(self.home)) as db:
            return db.execute('SELECT * FROM observations').fetchall()

    def routes(self):
        with learning.connection(learning.config_for(self.project)) as db:
            return learning_home.route_status(db)

    def turn(self, session, turn, text, *, loaded=(), previous=None):
        learning.observe(self.project, 'codex', session, turn, 'user', text, [],
                         target_turn=previous, defer_feedback=True)
        learning.observe(self.project, 'codex', session, turn, 'assistant',
                         'An example private project answer.', loaded)

    def use_and_correct(self, text='Correction: Always also include the original label.', session='one',
                        *, bind_home=True, all_loaded=False):
        versions = learning.source_inventory(learning.config_for(self.project))
        if not all_loaded:
            markdown = self.source / 'SKILL.md'
            versions = [version for version in versions if (Path(version['path']) == markdown) is bind_home]
        self.turn(session, 'read', 'A private project prompt for this example.', loaded=versions)
        self.turn(session, 'correction', text, previous='read')

    def test_completed_native_binding_routes_only_minimized_lesson_and_deduplicates(self):
        self.use_and_correct()
        self.use_and_correct(session='two')
        self.assertEqual({row['status'] for row in self.routes()}, {'forwarded', 'duplicate'})
        rows = self.home_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['skill'], 'report-labels')
        self.assertEqual(rows[0]['excerpt'], 'Correction: Always also include the original label.')
        self.assertNotIn('private project', rows[0]['details'])
        self.assertNotIn('answer', json.loads(rows[0]['details']))
        learning_home.validate_routes(learning.config_for(self.home), rows)
        with learning.connection(learning.config_for(self.home)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0], 1)
        self.assertIn(self.home, [call.args[0]['root'] for call in self.wake.call_args_list])

    def test_private_or_one_time_feedback_remains_local(self):
        self.use_and_correct('Correction: Always include the number 420 in the report.')
        self.use_and_correct('Correction: Fix this project report.', session='two')
        self.use_and_correct('Correction: Always label incident notes with Project Orchard.', session='three')
        self.use_and_correct('Correction: Always use Alice as the reviewer.', session='four')
        self.use_and_correct('Correction: Always send the notes to the on-call reviewer.', session='five')
        self.use_and_correct('Correction: Alice runs the review. Always include a label.', session='six')
        self.assertEqual([row['status'] for row in self.routes()], ['needs_review'] * 6)
        self.assertEqual(self.home_rows(), [])

    def test_same_name_uses_exact_read_and_ambiguous_mixed_read_stays_local(self):
        other = self.project / '.agents/skills' / self.source.name
        other.mkdir(parents=True)
        (other / 'SKILL.md').write_bytes((self.source / 'SKILL.md').read_bytes())
        self.use_and_correct(bind_home=False)
        self.assertEqual(self.routes(), [])
        self.assertEqual(self.home_rows(), [])
        self.use_and_correct(session='both', all_loaded=True)
        self.assertIn('Several skill sources', self.routes()[0]['reason'])
        self.assertEqual(self.home_rows(), [])
        self.use_and_correct(session='only-home')
        self.assertEqual(len(self.home_rows()), 1)

    def test_allowed_project_alias_routes_to_the_independently_enrolled_home_source(self):
        link = self.project / '.agents/skills' / self.source.name
        link.parent.mkdir(parents=True)
        link.symlink_to(self.source, target_is_directory=True)
        policy_path = self.project / learning.CONFIG
        raw = json.loads(policy_path.read_bytes())
        raw['linked_skill_roots'] = [str(self.source.parent)]
        write_json(policy_path, raw)
        self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.use_and_correct()
        self.assertEqual([row['status'] for row in self.routes()], ['forwarded'])
        rows = self.home_rows()
        self.assertEqual([row['skill'] for row in rows], [self.source.name])
        self.assertTrue(link.is_symlink())
        link.unlink()
        with self.assertRaisesRegex(ValueError, 'project link'):
            learning_home.validate_routes(learning.config_for(self.home), rows)

    def test_project_exclusion_prevents_routing_a_loaded_home_skill(self):
        policy_path = self.project / learning.CONFIG
        raw = json.loads(policy_path.read_bytes())
        raw['exclude'] = [self.source.name]
        write_json(policy_path, raw)
        self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.use_and_correct()
        self.assertEqual(self.routes(), [])
        self.assertEqual(self.home_rows(), [])

    def enroll_linked_owner(self, name):
        owner = self.home / 'work' / 'owner'
        owned = owner / '.agents/skills' / name
        owned.mkdir(parents=True)
        markdown = owned / 'SKILL.md'
        markdown.write_text((self.source / 'SKILL.md').read_text().replace(self.source.name, name))
        link = self.project / '.agents/skills' / name
        link.parent.mkdir(parents=True)
        link.symlink_to(owned, target_is_directory=True)
        policy_path = self.project / learning.CONFIG
        raw = json.loads(policy_path.read_bytes())
        write_json(owner / learning.CONFIG, raw)
        self.assertEqual(learning.main(['enable', str(owner)]), 0)
        raw['linked_skill_roots'] = [str(owned.parent)]
        write_json(policy_path, raw)
        self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        return owner, markdown, link

    def test_allowed_alias_routes_to_an_independently_enrolled_project_owner(self):
        owner, markdown, link = self.enroll_linked_owner(self.source.name)
        active = learning.config_for(self.project)
        loaded = [entry for entry in learning.source_inventory(active) if Path(entry['path']) == markdown]
        self.assertEqual(len(loaded), 1)
        for session in ('one', 'two'):
            self.turn(session, 'read', 'A private project prompt for this example.', loaded=loaded)
            self.turn(session, 'correction', 'Correction: Always also include the original label.', previous='read')
        self.assertEqual({row['status'] for row in self.routes()}, {'forwarded', 'duplicate'})
        self.assertEqual(self.home_rows(), [])
        owner_policy = learning.config_for(owner)
        with learning.connection(owner_policy) as db:
            rows = db.execute('SELECT * FROM observations').fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['excerpt'], 'Correction: Always also include the original label.')
            self.assertNotIn('private project', rows[0]['details'])
            learning_home.validate_routes(owner_policy, rows)
        self.assertTrue(link.is_symlink())
        (owner_policy['state'] / 'enabled').unlink()
        with self.assertRaisesRegex(ValueError, 'Destination Learning approval changed'):
            learning_home.validate_routes(owner_policy, rows)

    def test_project_timer_limits_home_delivery_to_its_own_queue(self):
        from scripts import learning_after_turn, learning_batch, learning_scheduler as scheduler, learning_worker

        path = self.project / learning.CONFIG
        raw = json.loads(path.read_bytes())
        raw['automation'].update(scheduler={'drain_queue': False}, periodic_review={'enabled': False})
        write_json(path, raw)
        write_json(self.home / learning.CONFIG, {**raw, 'scope': 'home'})
        self.assertEqual(learning.main(['enable', str(self.home)]), 0)
        home = learning.config_for(self.home)
        owner, _, _ = self.enroll_linked_owner('report-other')
        config = learning.config_for(self.project)
        with patch.object(learning_home, 'dispatch'):
            self.use_and_correct(session='other', bind_home=False)
            self.use_and_correct(session='personal')
        now = scheduler.time.time()
        stamp = scheduler._timestamp(now).isoformat()
        with learning.connection(home) as db:
            learning_batch.due(db, home['automation'])
            db.execute('UPDATE learning_automation_schedule SET last_started_at=? WHERE id=1', (stamp,))
            learning_after_turn.ensure_schema(db)
            db.execute("INSERT INTO after_turn_queue(witness,topic,row_ids,source_harness,source_session,"
                       "source_turn,created_at,updated_at) VALUES('older','sample','[]','codex','a','1',?,?)",
                       (stamp, stamp))
            self.assertFalse(scheduler.ready(db, home))
        with learning.connection(config) as db:
            learning_batch.due(db, config['automation'])
            db.execute('UPDATE learning_automation_schedule SET last_started_at=? WHERE id=1', (stamp,))
            self.assertTrue(scheduler.next_queued(db, config))
            self.assertFalse(scheduler.ready(db, config))
            marker = learning.learning_state(self.home) / 'enabled'
            held = marker.rename(marker.with_name('withheld'))
            self.assertFalse(learning_home.pending_home_delivery(db, config))
            held.rename(marker)
            self.assertTrue(learning_home.pending_home_delivery(db, config))
        self.wake.reset_mock()
        records = {k: v for k, v in scheduler.registry.read().items() if v['root'] == str(self.project)}
        scheduler._tick(records, dry_run=False)
        with (patch.object(scheduler.time, 'time', return_value=now + 3600),
              patch.object(scheduler, '_launchagent_active', return_value=True),
              patch.object(scheduler, 'start', wraps=scheduler.start) as arm,
              patch.object(learning_worker, 'work') as ordinary):
            records = {k: v for k, v in scheduler.registry.read().items() if v['root'] == str(self.project)}
            scheduler._tick(records, dry_run=False)
            self.wake.assert_called_once_with(config, scheduler=True, home_delivery=True)
            self.wake.reset_mock()
            with learning.private_worker_file(config['state'] / 'worker.lock') as lock:
                self.assertEqual(learning.main(['work', str(self.project), '--scheduler', '--home-delivery',
                                                '--lock-fd', str(os.dup(lock.fileno()))]), 0)
            ordinary.assert_not_called()
            arm.assert_called_once_with(home)
        self.wake.assert_not_called()
        self.assertEqual(len(self.home_rows()), 1)
        with learning.connection(home) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT status FROM after_turn_queue')], ['pending', 'pending'])
            self.assertEqual(scheduler.next_queued(db, home)['witness'], 'older')
            self.assertFalse(scheduler.ready(db, home))
        with learning.connection(config) as db:
            self.assertFalse(learning_home.pending_home_delivery(db, config))
            self.assertEqual(dict(db.execute('SELECT session,status FROM home_lesson_routes')),
                             {'personal': 'forwarded', 'other': 'pending'})
            self.assertTrue(scheduler.next_queued(db, config))
        with learning.connection(learning.config_for(owner)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM observations').fetchone()[0], 0)

    def test_cannot_forward_after_origin_changes_or_retarget_after_source_changes(self):
        self.use_and_correct()
        rows = self.home_rows()
        home = learning.config_for(self.home)
        learning_home.validate_routes(home, rows)
        with (self.source / 'SKILL.md').open('a') as stream:
            stream.write('Keep a revised label.\n')
        with self.assertRaisesRegex(ValueError, 'loaded home skill moved or changed'):
            learning_home.validate_routes(home, rows)
        raw = json.loads((self.project / learning.CONFIG).read_text())
        raw['automation']['improve'] = False
        write_json(self.project / learning.CONFIG, raw)
        with self.assertRaisesRegex(ValueError, 'Project Learning approval changed'):
            learning_home.validate_routes(home, rows, check_version=False)

    def test_cancelled_feedback_does_not_enter_home_journal(self):
        loaded = learning.source_inventory(learning.config_for(self.project))
        self.turn('one', 'read', 'Summarize labels.', loaded=loaded)
        learning.observe(self.project, 'codex', 'one', 'cancelled', 'user',
                         'Correction: Always also include the original label.', [],
                         target_turn='read', defer_feedback=True)
        self.turn('one', 'later', 'A separate task.')
        self.assertEqual(self.routes(), [])
        self.assertEqual(self.home_rows(), [])
