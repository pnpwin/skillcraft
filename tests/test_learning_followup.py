"""Permission and version boundaries for independent post-publication tasks."""
from copy import deepcopy
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import unittest
from unittest.mock import patch

from scripts import learning, learning_automation, learning_dispatch, learning_promotion, learning_publications
from scripts import learning_worker
from scripts.utils import tree_hash, write_json
from tests import isolated_home


class FollowupFixture(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(isolated_home())
        self.enterContext(patch.object(learning, 'wake'))
        self.enterContext(patch.object(learning, 'register_enrollment'))
        # Comparisons bind their runner on first import. Patch it before
        # a scheduled batch can import it under the temporary runtime mock.
        self.enterContext(patch('scripts.learning_history_repeated.run_model',
                                side_effect=AssertionError('unexpected repeated-task comparison')))
        self.enterContext(patch('scripts.runtime.run_model', side_effect=self.fail))
        self.project = self.home / 'work'
        self.skill = self.project / '.agents' / 'skills' / 'ledger'
        self.skill.mkdir(parents=True)
        self.manifest = self.skill / 'SKILL.md'
        self.manifest.write_text('---\nname: ledger\ndescription: Report invoice counts.\n---\nReport the total.\n')
        self.policy = learning_automation.automatic_policy('project', 'codex', 'test-model')
        self.rules = self.policy['automation']
        self.rules.update(ab_before_apply=True, followup_comparisons=True, auto_apply=False,
                          periodic_review={'enabled': False})
        self.enable()

    def enable(self):
        from types import SimpleNamespace
        write_json(self.project / learning.CONFIG, self.policy)
        learning.enable_learning(SimpleNamespace(
            project=self.project, auto_import=False, preview_linked_roots=False,
            approve_linked_root=[], linked_roots_preview_sha256=None), None)
        self.config = learning.config_for(self.project)
        self.state = self.config['state']

    def publish(self, uid='fixture', *, new=False):
        before = None
        promotion = {'source': str(self.skill), 'before_hash': None, 'timestamp': 1, 'pending': False}
        if not new:
            backup = self.state / 'promotion' / uid / 'before'
            shutil.copytree(self.skill, backup)
            before = tree_hash(backup)
            promotion.update(backup=str(backup), before_hash=before, before_modes=learning_promotion.tree_modes(backup))
            self.manifest.write_text(self.manifest.read_text() + 'Use labels for ' + uid + '.\n')
        after = tree_hash(self.skill)
        promotion.update(after_hash=after, after_modes=learning_promotion.tree_modes(self.skill))
        record = {'id': uid, 'kind': 'new' if new else 'revision', 'name': 'ledger', 'status': 'applied_checked',
                  'source_path': None if new else str(self.skill), 'source_hash': before,
                  'target_path': str(self.skill), 'candidate_hash': after, 'promotion': promotion,
                  'catalog': {'verified': True, 'target_hash': after}}
        learning_publications.record_publication(self.state, record, origin='scheduled')
        self.receipt = self.state / 'candidates' / uid / 'candidate.json'
        write_json(self.receipt, record)
        return record

    def assess(self, *, kind='scheduled', background=True, report_status='done'):
        report = {'status': report_status, 'trigger': {'kind': kind}}
        with (learning.connection(self.config) as db,
              learning_dispatch.automatic(self.config, db, background=background)):
            learning_worker._assess_due(self.config, db, report, lambda: learning.config_for(self.project))
        return report.get('followup_comparisons', {})

    def opened(self):
        with learning.connection(self.config) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='followup_publications'").fetchone():
                return []
            return [dict(row) for row in db.execute('SELECT * FROM followup_publications')]


class FollowupWindowTests(FollowupFixture):
    def test_old_approval_and_denials_cannot_open_an_experiment(self):
        self.publish()
        for key in ('absent', 'false', 'no_ab', 'capture', 'comparison', 'background', 'reuse', 'sources'):
            with self.subTest(key=key):
                self.rules['permissions'] = {key: False} if key in learning_automation.PERMISSIONS else {}
                self.rules['continuous_learning']['track_reuse_after_patch'] = key != 'reuse'
                self.policy['sources'] = ['evals'] if key == 'sources' else ['sessions']
                self.rules.update(followup_comparisons=key != 'false', ab_before_apply=key != 'no_ab')
                if key == 'absent':
                    self.rules.pop('followup_comparisons')
                self.enable()
                if key == 'absent':
                    self.assertNotIn('followup_comparisons', self.config['automation_inputs'])
                    self.assertNotIn('followup_grant', json.loads((self.state / 'enabled').read_text()))
                self.assertNotIn('publications', self.assess())
                self.assertEqual(self.opened(), [])

    def test_grant_has_a_fixed_ceiling_and_never_grants_capture_of_full_dialogue_or_publication(self):
        from scripts import learning_followup
        self.assertFalse(learning_automation.capture_tasks(self.rules))
        self.assertFalse(learning_automation.permits(self.config, 'publication'))
        self.assertTrue(learning_followup.grant(self.config))
        for bad in (None, {}, 1, 'true'):
            with self.assertRaises(ValueError):
                learning_automation.parse_automation({'automation': {'followup_comparisons': bad}})
        with learning.connection(self.config) as db:
            db.execute('PRAGMA query_only=ON')
            status = learning_followup.status(db, self.config)
            self.assertEqual((status['max_calls_24h'], status['max_input_bytes_24h']), (4, 512000))
            self.assertNotIn('ledger', json.dumps(status))
            self.assertNotIn(str(self.project), json.dumps(status))
        self.assertEqual(self.opened(), [])
        self.config['automation_inputs']['followup_comparisons']['max_calls_24h'] = 5
        self.assertIsNone(learning_followup.grant(self.config))

    def test_only_a_scheduled_pass_after_publication_starts_the_window(self):
        self.publish()
        for kind in ('manual', 'pair', 'after_turn', 'catchup'):
            self.assertFalse(self.assess(kind=kind))
        self.assertFalse(self.assess(background=False))
        self.assertFalse(self.assess(report_status='in_progress'))
        self.assertEqual(self.opened(), [])
        with (patch('scripts.learning_batch._plan', return_value=[]),
              learning.private_worker_file(self.state / 'worker.lock') as lock):
            result = learning_worker.work(self.config, lock_fd=os.dup(lock.fileno()))
        self.assertEqual(result['trigger']['kind'], 'scheduled')
        self.assertEqual(result['followup_comparisons']['publications'], 1)
        self.assertEqual(len(self.opened()), 1)

    def test_cutoff_includes_pending_users_and_survives_repeat_but_not_reapproval(self):
        from scripts import learning_followup
        record = self.publish()
        learning.observe(self.project, 'codex', 'old', 'one', 'user', 'Count these invoices.', [])
        self.assertEqual(self.assess()['publications'], 1)
        initial, = self.opened()
        self.assertGreater(initial['opened_ms'], 1000)
        self.assertEqual(initial['after_seq'], 1)
        self.assertEqual(initial['version'], record['candidate_hash'])
        self.assertEqual(initial['previous_version'], record['source_hash'])
        learning.observe(self.project, 'codex', 'new', 'two', 'user', 'Reconcile the second ledger.', [])
        self.assess()
        self.assertEqual(self.opened(), [initial])
        self.enable()
        with learning.connection(self.config) as db:
            self.assertEqual(learning_followup.status(db, self.config)['publications'], 0)
        self.assess()
        fresh, = self.opened()
        self.assertEqual(fresh['after_seq'], 2)
        self.assertNotEqual(fresh['grant_id'], initial['grant_id'])

    def test_no_predecessor_and_replacement_use_distinct_boundaries(self):
        first = self.publish(new=True)
        self.assess()
        old, = self.opened()
        self.assertIsNone(old['previous_version'])
        learning.observe(self.project, 'codex', 'older', 'turn', 'user', 'Unfinished request.', [])
        second = self.publish('second')
        second['publication']['created_at'] = 2
        write_json(self.receipt, second)
        self.assess()
        fresh, = self.opened()
        self.assertEqual(fresh['previous_version'], first['candidate_hash'])
        self.assertNotEqual(fresh['publication_id'], old['publication_id'])
        self.assertEqual(fresh['after_seq'], 1)

    def test_unconfirmed_or_inactive_records_and_edits_do_not_count(self):
        candidate = self.publish()
        self.assertEqual(self.assess()['publications'], 1)
        for key, field, value in (('catalog', 'verified', False), ('catalog', 'target_hash', '0'*64),
                                  ('promotion', 'pending', True), ('publication', 'active', False),
                                  ('publication', 'before_hash', '1'*64), ('publication', 'event_id', 'other'),
                                  ('publication', 'before_path', None), ('publication', 'after_path', str(self.skill))):
            with self.subTest(key=key, field=field):
                altered = deepcopy(candidate)
                altered[key][field] = value
                write_json(self.receipt, altered)
                self.assertEqual(self.assess()['publications'], 0)
                self.assertEqual(self.opened(), [])
        write_json(self.receipt, candidate)
        for path in (self.skill, *(Path(candidate['publication'][k]) for k in ('before_path', 'after_path'))):
            self.assertEqual(self.assess()['publications'], 1)
            file = path / 'SKILL.md'
            data = file.read_bytes()
            file.write_bytes(data + b'edit')
            self.assertEqual(self.assess()['publications'], 0)
            file.write_bytes(data)

    def test_direct_worker_publication_never_materializes_another_snapshot(self):
        proposal = self.home / 'proposal'
        shutil.copytree(self.skill, proposal)
        (proposal / 'SKILL.md').write_text(self.manifest.read_text() + 'Use the new label.\n')
        promotion = learning_promotion.promote(self.skill, proposal, tree_hash(self.skill), self.state,
                                               expected_candidate_hash=tree_hash(proposal))
        report = {'skill': 'ledger', 'status': 'applied', 'promotion': promotion}
        path = self.state / 'revisions' / 'check' / 'ledger' / 'report.json'
        write_json(path, report)
        self.assertEqual(self.assess()['publications'], 0)
        report['catalogs'] = {'codex': {'verified': True, 'target_hash': promotion['after_hash']}}
        write_json(path, report)
        self.assertEqual(self.assess()['publications'], 1)
        self.assertFalse((self.state / 'publications').exists())

    def test_withdrawal_during_last_read_stops_registration(self):
        self.publish()
        original = learning_promotion._tree_hash
        marker = self.state / 'enabled'

        def withdraw(path, **kwargs):
            result = original(path, **kwargs)
            if path == self.skill:
                marker.unlink()
            return result

        with patch.object(learning_promotion, '_tree_hash', side_effect=withdraw):
            self.assertEqual(self.assess()['status'], 'unavailable')
        self.assertFalse(marker.exists())
        self.assertEqual(self.opened(), [])

    def test_edit_while_waiting_for_a_writer_or_commit_cancels_the_window(self):
        from scripts import learning_followup

        event = self.publish()['publication']
        for lock, root in (('BEGIN IMMEDIATE', self.skill), ('BEGIN', Path(event['before_path']))):
            file = root / 'SKILL.md'
            original = file.read_bytes()
            with (self.subTest(lock=lock), learning.connection(self.config) as db,
                  closing(sqlite3.connect(self.state / 'journal.sqlite')) as other):
                db.execute('PRAGMA journal_mode=DELETE')
                other.execute(lock)
                other.execute('SELECT count(*) FROM messages').fetchone()

                def release(_delay):
                    file.write_bytes(original + b'new content')
                    other.rollback()

                with patch('scripts.learning_scheduler_registry.time.sleep', side_effect=release) as waited:
                    result = learning_followup.refresh(self.config, db, reload_config=lambda: self.config)
                waited.assert_called_once()
                self.assertEqual(result['status'], 'unavailable')
                self.assertFalse(db.in_transaction)
                self.assertEqual(self.opened(), [])
                file.write_bytes(original)
        self.assertEqual(self.assess()['publications'], 1)
