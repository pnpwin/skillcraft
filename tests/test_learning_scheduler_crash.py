"""Crash a scheduled worker on either side of the actual filesystem exchange.

Run as python -B -m unittest tests.test_learning_scheduler_crash.
The fixture uses isolated projects, a synthetic reviewer and a fake catalog.
"""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch


HERE = Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / 'plugins/skillcraft/skills/skillcraft'))
sys.path.insert(0, str(ROOT))

from scripts import learning, learning_promotion, learning_scheduler as scheduler
from scripts.utils import read_json, tree_hash, write_json
from tests import test_learning_task_review as fixtures


def fixture_worker(stage, argv):
    """Run the real CLI entry with deterministic responses and no provider access."""
    from scripts import learning_candidates, learning_worker, runtime

    # Reuse the synthetic responses without creating a second project or
    # enrolling the same scope again in the child process.
    case = fixtures.TaskReviewTests()
    case.project = Path.home() / 'project'
    case.skill = case.project / '.agents/skills/report-owners'
    case.old = 'Write a report of all owners from the supplied ledger.'
    case.step = 'Keep the most recent owner for each account.'
    case.decision = 'draft'
    case.last_two = False
    case.script_path = case.reference_path = None
    case.verdict = 'approve'
    case.calls = []

    def trace(message):
        with (Path.home() / 'calls.log').open('a') as log:
            print(message, file=log, flush=True)

    def fake(label, response):
        def run(*args, **kwargs):
            trace(label)
            return response(*args, **kwargs)
        return run

    def unexpected(*args, **kwargs):
        trace('unexpected-subprocess-or-provider')
        raise AssertionError('The fixture forbids real providers and nested processes')

    original = learning_promotion._atomic_exchange

    def exchange(*args, **kwargs):
        if stage == 'before':
            trace('crash-before')
            os._exit(73)
        result = original(*args, **kwargs)
        trace('swap')
        if stage == 'after':
            trace('crash-after')
            os._exit(73)
        return result

    # These process-local overrides cannot affect the parent or later workers.
    runtime._run_once = unexpected
    subprocess.Popen = unexpected
    runtime.run_model = fake('draft', case.propose)
    learning_worker.run_model = fake('judge', case.judge)
    learning_candidates.native_catalog_probe = lambda *a, **kw: fake('catalog', case.catalog)
    learning_promotion._atomic_exchange = exchange
    return learning.main(argv)


class SchedulerCrashTest(unittest.TestCase):
    def run_scenario(self, stage):
        original_wake = learning.wake
        original_spawn = subprocess.Popen
        case = fixtures.TaskReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        home = case.project.parent
        self.enterContext(patch.dict(os.environ, {
            'HOME': str(home), 'TMPDIR': str(home),
            'PATH': os.pathsep.join((str(Path(sys.executable).parent), '/usr/bin', '/bin')),
            'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.enterContext(patch.object(scheduler, '_launchagent_active', return_value=False))
        case.policy['automation'].update(
            scheduler={'idle_minutes': 1},
            periodic_review={'enabled': False},
            permissions={'capture': True, 'background': True, 'publication': stage != 'deny',
                         'comparison': False},
            ab_before_apply=False,
        )
        case.enable(existing=True)
        case.capture('north', repair=True)
        case.capture('south')
        original_hash = tree_hash(case.skill)
        # Simulate the passage of idle time without waiting or starting a timer.
        with patch.object(scheduler.time, 'time', return_value=time.time() - 100):
            scheduler._note_activity(case.config)

        def rows(table):
            return [tuple(row) for row in case.db.execute(f'SELECT id,status FROM {table} ORDER BY id')]

        def calls():
            return (home / 'calls.log').read_text().splitlines()

        def run_tick(phase, reason, expected_codes):
            children = []

            def spawn(command, **kwargs):
                self.assertEqual(command[3], 'work')
                self.assertIn('--scheduler', command)
                self.assertIn('--lock-fd', command)
                # Retain wake's real cwd, inherited lock, stdio and detached session.
                child = original_spawn([sys.executable, '-B', str(HERE), '--fixture-worker',
                                        phase, *command[3:]], **kwargs)
                children.append(child)
                return child

            with patch.object(learning, 'wake', original_wake), patch.object(subprocess, 'Popen', side_effect=spawn):
                result = scheduler.tick()
                try:
                    codes = [child.wait(timeout=20) for child in children]
                finally:
                    for child in children:
                        if child.poll() is None:
                            child.kill()
                            child.wait()
            self.assertEqual([scope['reason'] for scope in result['scopes']], [reason], result)
            if codes != expected_codes:
                log = case.config['state'] / 'worker.log'
                self.fail(f'Unexpected exits {codes}. {log.read_text()[-1500:] if log.exists() else ""}')

        if stage == 'deny':
            run_tick(stage, 'started', [0])
            self.assertEqual(original_hash, tree_hash(case.skill))
            self.assertEqual(case.lesson()['verification_status'], 'awaiting_checks')
            self.assertEqual(calls(), ['draft'])
            self.assertEqual(rows('learning_batches'), [(1, 'awaiting_checks')])
        else:
            phase = 'after' if stage.startswith('revoke') else stage
            run_tick(phase, 'started', [73])
            self.assertEqual(rows('learning_batches'), [(1, 'running')])
            self.assertEqual(rows('learning_batch_items'), [(1, 'running')])
            pending, = learning.staged_candidates(case.config['state'])
            self.assertEqual(pending['status'], 'applying')
            self.assertEqual(tree_hash(case.skill) == original_hash, phase == 'before')
            self.assertEqual(calls().count('swap'), int(phase == 'after'))
            if stage.startswith('revoke'):
                before = calls()
                if stage == 'revoke-after-turn':
                    # Early automatic batches store the pending topic in manual_topic.
                    case.db.execute("UPDATE learning_batches SET manual_topic=(SELECT topic FROM learning_batch_items "
                                    "WHERE batch_id=1),after_turn_id=1 WHERE id=1")
                    case.db.execute("UPDATE after_turn_queue SET batch_id=1,status='running' WHERE id=1")
                    case.db.commit()
                elif stage == 'revoke-retry':
                    case.db.execute("UPDATE learning_batches SET manual_topic='retry-lesson:fixture',"
                                    "schedule_kind='automatic_retry' WHERE id=1")
                    case.db.commit()
                partial = stage == 'revoke-publication'
                case.policy['automation']['permissions']['publication' if partial else 'background'] = False
                write_json(case.project / learning.CONFIG, case.policy)
                if partial:
                    self.assertEqual(learning.main(['enable', str(case.project)]), 0)
                    current = scheduler._load(case.project, None)
                    self.assertTrue(current['learning_permissions']['background'])
                    self.assertFalse(current['learning_permissions']['publication'])
                else:
                    self.assertIsNone(scheduler._load(case.project, None))
                if stage in {'revoke-edited', 'revoke-identical', 'revoke-legacy'}:
                    if stage == 'revoke-edited':
                        (case.skill / 'owner-edit.txt').write_text('An owner edit after the crash.\n')
                    elif stage == 'revoke-identical':
                        prior = case.skill.with_name('before-owner-replacement')
                        case.skill.rename(prior)
                        shutil.copytree(prior, case.skill)
                        self.assertEqual(tree_hash(prior), tree_hash(case.skill))
                        self.assertEqual(learning_promotion.tree_modes(prior), learning_promotion.tree_modes(case.skill))
                        self.assertNotEqual(prior.stat().st_ino, case.skill.stat().st_ino)
                    else:
                        receipt = case.config['state'] / 'promotion' / pending['id'] / 'promotion-record.json'
                        publication = read_json(receipt)
                        publication.pop('directory_identity')
                        write_json(receipt, publication)
                    owner_inode = case.skill.stat().st_ino
                    edited = tree_hash(case.skill)
                    run_tick('repeat', 'publication_recovery_blocked', [])
                    self.assertEqual(tree_hash(case.skill), edited)
                    self.assertEqual(case.skill.stat().st_ino, owner_inode)
                    still_pending, = learning.staged_candidates(case.config['state'])
                    self.assertEqual(still_pending['status'], 'applying')
                else:
                    dry_run = scheduler.tick(dry_run=True)
                    self.assertEqual([scope['reason'] for scope in dry_run['scopes']],
                                     ['would_check_publication_recovery'])
                    self.assertNotEqual(tree_hash(case.skill), original_hash)
                    run_tick('repeat', 'publication_rolled_back', [])
                    self.assertEqual(tree_hash(case.skill), original_hash)
                    recovered, = learning.staged_candidates(case.config['state'])
                    self.assertEqual(recovered['status'], 'rolled_back')
                    if not partial:
                        run_tick('repeat', 'policy_unavailable_or_disabled', [])
                self.assertEqual(calls(), before)
                return
            run_tick('recover', 'started', [0])
            self.assertEqual(rows('learning_batches'), [(1, 'done')])
            self.assertEqual(case.lesson()['verification_status'], 'applied_checked')
            self.assertEqual(tree_hash(case.skill), case.lesson()['applied_version'])
            self.assertNotEqual(tree_hash(case.skill), original_hash)
            self.assertEqual(calls().count('draft'), 1)
            self.assertEqual(calls().count('swap'), 1)
            self.assertEqual(calls().count('catalog'), 1)
            if stage == 'after':
                self.assertEqual(calls().count('judge'), 1)
        self.assertEqual(rows('learning_batch_items'), [(1, 'done')])
        self.assertEqual(rows('after_turn_queue'), [(1, 'done'), (2, 'done')])
        self.assertNotIn('unexpected-subprocess-or-provider', calls())
        end_state = (tree_hash(case.skill), calls(), rows('learning_batches'), rows('learning_batch_items'))
        run_tick('repeat', 'not_due', [])
        self.assertEqual(end_state, (tree_hash(case.skill), calls(), rows('learning_batches'),
                                     rows('learning_batch_items')))

    def test_worker_lost_before_exchange(self):
        self.run_scenario('before')

    def test_worker_lost_after_exchange(self):
        self.run_scenario('after')

    def test_publication_denied(self):
        self.run_scenario('deny')

    def test_revocation_after_exchange_rolls_back_without_new_work(self):
        self.run_scenario('revoke')

    def test_only_publication_revoked_after_exchange(self):
        self.run_scenario('revoke-publication')

    def test_revocation_preserves_owner_edits_after_exchange(self):
        self.run_scenario('revoke-edited')

    def test_revocation_preserves_an_identical_replacement_after_exchange(self):
        self.run_scenario('revoke-identical')

    def test_revocation_blocks_a_legacy_exchange_without_directory_identity(self):
        self.run_scenario('revoke-legacy')

    def test_revocation_after_early_batch_exchange(self):
        self.run_scenario('revoke-after-turn')

    def test_revocation_after_automatic_retry_exchange(self):
        self.run_scenario('revoke-retry')


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--fixture-worker':
        sys.exit(fixture_worker(sys.argv[2], sys.argv[3:]))
    unittest.main(verbosity=2)
