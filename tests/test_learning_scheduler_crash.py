"""Crash a scheduled worker on either side of the actual filesystem exchange.

Run as python -B -m unittest tests.test_learning_scheduler_crash.
The fixture uses isolated projects, a synthetic reviewer and a fake catalog.
"""
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
import io
import os
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch


# The standalone worker needs the same path setup from tests/__init__.py as unittest.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import test_learning_task_review as fixtures
from scripts import learning, learning_promotion, learning_scheduler as scheduler
from scripts.utils import read_json, tree_hash, write_json


HERE = Path(__file__).resolve()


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
    def run_scenario(self, stage, *, backfill=False):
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
        if backfill:
            from scripts.learning_desktop import _insert_pair

            # A reserved example changes the journal without introducing a
            # second eligible training topic or adding to the worker's budget.
            reserved = read_json(case.project / 'evals/holdout.json')['evals'][0]['prompt']
            with learning.connection(case.config) as db:
                for expected in (True, False):
                    self.assertIs(_insert_pair(db, case.config, 'archive', 'older', reserved,
                                               'An old answer.', allow_partial=True), expected)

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

    def test_overdue_worker_after_desktop_recovery_uses_one_draft_and_no_publication(self):
        self.run_scenario('deny', backfill=True)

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

    def ordinary_revision(self, case, *, before_swap=False):
        state = case.config['state']
        source = case.skill.resolve()
        name = source.name
        before = tree_hash(source)
        checkpoint = case.db.execute("INSERT INTO checkpoints(witness,status) VALUES (?,'done')",
                                     (f'automation:1:{name}',)).lastrowid
        attempt = state / 'revisions' / str(checkpoint) / name
        case.db.execute("INSERT INTO revisions(checkpoint,skill,version,status,path) VALUES (?,?,?,'running',?)",
                        (checkpoint, name, before, str(attempt)))
        case.db.commit()
        candidate = attempt / 'candidate' / name
        shutil.copytree(source, candidate)
        (candidate / 'SKILL.md').write_text('Synthetic revision awaiting native catalog confirmation.\n')
        after = tree_hash(candidate)
        modes = learning_promotion.tree_modes(candidate)
        policy_hash = case.config['fingerprint']
        write_json(attempt / 'report.json', {
            'status': 'qualified', 'scheduled': True, 'skill': name, 'policy_hash': policy_hash,
            'source': str(source), 'source_canonical': str(source), 'before': before, 'candidate_hash': after,
            'source_modes': learning_promotion.tree_modes(source), 'candidate': str(candidate),
        })
        write_json(attempt / 'activation-intent.json', {
            'schema_version': 1, 'source': str(source), 'name': name, 'policy_hash': policy_hash,
            'before_hash': before, 'after_hash': after, 'candidate_modes': modes,
            'passed_ab': True, 'trigger_validation': 'passed', 'auto_apply': True, 'protected_cases': [],
        })

        def promote():
            return learning_promotion.promote(
                source, candidate, before, state, expected_candidate_hash=after, expected_candidate_modes=modes,
                track_directory_identity=True, record_path=attempt / 'promotion.json')

        if before_swap:
            with (patch.object(learning_promotion, '_atomic_exchange', side_effect=OSError('interrupted')),
                  self.assertRaisesRegex(OSError, 'interrupted')):
                promote()
        else:
            promote()
        self.assertEqual(learning.staged_candidates(state), [])
        self.assertEqual(tree_hash(source), before if before_swap else after)
        return attempt, before, after

    def test_revision_rechecks_the_project_grant_after_waiting_for_promotion(self):
        for boundary in ('lock', 'receipt', 'partial', 'prior', 'replaced'):
            with self.subTest(boundary=boundary):
                self._revision_reapproved(boundary)

    def _revision_reapproved(self, boundary):
        with self._ordinary_revision_scope() as case:
            attempt, before, after = self.ordinary_revision(case)
            marker = case.config['state'] / 'enabled'
            original = marker.read_bytes()
            receipt = attempt / 'catalog-rollback.json'
            if boundary == 'prior':
                with (patch.object(learning_promotion, '_atomic_exchange', side_effect=OSError('interrupted')),
                      self.assertRaisesRegex(OSError, 'interrupted')):
                    learning_promotion.rollback(case.skill, read_json(attempt / 'promotion.json'), case.config['state'],
                                                record_path=receipt, require_directory_identity=True)
                previous = receipt.read_bytes()
            exchanges = case.config['state'] / 'exchanges'
            original_stages = set(exchanges.iterdir())
            marker.unlink()
            lock = learning_promotion._lock
            write = learning_promotion.write_recovery_record
            entered = []

            def reapprove():
                marker.write_bytes(original)
                entered.append(True)

            def after_lock(state):
                descriptor = lock(state)
                if boundary == 'lock':
                    reapprove()
                return descriptor

            def after_receipt(path, value):
                installed = write(path, value)
                if boundary != 'lock' and path == receipt:
                    reapprove()
                    if boundary == 'partial':
                        marker.write_bytes(b'{"config_sha256":')
                    elif boundary == 'replaced':
                        receipt.rename(attempt / 'previous.json')
                        receipt.write_bytes(b'owner copy')
                return installed

            with (patch.object(learning_promotion, '_lock', after_lock),
                  patch.object(learning_promotion, 'write_recovery_record', after_receipt)):
                report, = scheduler.tick()['scopes']
            self.assertEqual('policy_unavailable_or_disabled' if boundary == 'partial' else 'policy_restored',
                             report['reason'])
            self.assertEqual([True], entered)
            self.assertEqual(tree_hash(case.skill), after)
            self.assertEqual(read_json(attempt / 'report.json')['status'], 'qualified')
            if boundary == 'replaced':
                self.assertEqual(b'owner copy', receipt.read_bytes())
                return
            self.assertEqual(original_stages, set(exchanges.iterdir()))
            if boundary == 'prior':
                self.assertEqual(previous, receipt.read_bytes())
            if boundary in ('receipt', 'partial'):
                from scripts import learning_candidates, learning_worker

                marker.write_bytes(original)
                result = read_json(attempt / 'report.json')
                result.update(status='verifying_catalog', promotion=read_json(attempt / 'promotion.json'))
                name = case.skill.name
                settings = {**case.config['skills'][name], 'harnesses': case.config['automation']['harnesses']}

                def probe(path, **_kwargs):
                    return {'harness': 'codex', 'path': str(path), 'hash': after, 'enabled': True}

                with patch.object(learning_candidates, 'native_catalog_probe', return_value=probe) as catalog:
                    learning_worker.finish_scheduled_promotion(
                        case.config, settings, case.skill, result, attempt, db=case.db, name=name)
                self.assertEqual('applied', result['status'])
                catalog.assert_called_once()
                self.assertFalse(receipt.exists())
                self.assertEqual(tree_hash(case.skill), after)
                return
            marker.unlink()
            self.assertEqual(scheduler.tick()['scopes'][0]['reason'], 'publication_rolled_back')
            self.assertEqual(tree_hash(case.skill), before)

    def test_timer_reports_a_committed_revision_when_a_later_recheck_defers(self):
        from scripts import learning_profile

        with self._ordinary_revision_scope() as case:
            state = case.config['state']
            marker = state / 'enabled'
            other = case.skill.with_name('ledger-entries')
            shutil.copytree(case.skill, other)
            self.ordinary_revision(case)
            case.skill = other
            self.ordinary_revision(case)
            claim = learning_profile._lock_recovery_enrollment
            waits = []
            claimed = []

            def wait(delay):
                waits.append(delay)
                if len(waits) == 1:
                    marker.unlink()
                return len(waits) == 1

            def acquire(root, locks):
                claim(root, locks)
                claimed.append(True)
                if len(claimed) == 2:
                    locks.enter_context(patch.object(learning, 'read_learning_config', side_effect=OSError(5, 'I/O')))

            with (learning.private_worker_file(state / 'timer.lock') as lock,
                  patch.object(learning_profile, '_lock_recovery_enrollment', acquire),
                  patch.object(scheduler, '_standard_timer_allowed', return_value=True),
                  patch.object(scheduler, '_wait_for_idle', wait)):
                scheduler.serve(case.project, None, os.dup(lock.fileno()))
            self.assertEqual(2, len(claimed))
            self.assertEqual(2, len(waits))
            self.assertCountEqual(['blocked', 'running'], [row[0] for row in case.db.execute('SELECT status FROM revisions')])
            record, = scheduler.registry.read().values()
            self.assertEqual('publication_rolled_back', record.get('reason'))
            self.assertEqual('publication_rolled_back', scheduler.tick()['scopes'][0]['reason'])
            self.assertEqual(['blocked', 'blocked'], [row[0] for row in case.db.execute('SELECT status FROM revisions')])
            self.assertEqual('policy_unavailable_or_disabled', scheduler.tick()['scopes'][0]['reason'])

    def test_active_timer_keeps_a_new_policy_after_restoring_an_old_revision(self):
        with self._ordinary_revision_scope() as case:
            _, before, _ = self.ordinary_revision(case)
            state = case.config['state']
            marker, policy = state / 'enabled', case.project / learning.CONFIG
            old_policy, old_grant = policy.read_bytes(), marker.read_bytes()
            case.policy['automation']['scheduler']['idle_minutes'] = 2
            write_json(policy, case.policy)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(0, learning.main(['enable', str(case.project)]))
            new_policy, new_grant = policy.read_bytes(), marker.read_bytes()
            self.assertNotEqual(case.config['fingerprint'], learning.config_for(case.project)['fingerprint'])
            policy.write_bytes(old_policy)
            marker.write_bytes(old_grant)
            private = learning.private_worker_file
            waits = []

            def advance(delay):
                waits.append(delay)
                if len(waits) == 1:
                    marker.unlink()
                return len(waits) <= 2

            def enable(path):
                stream = private(path)
                if path == state / 'worker.lock':
                    policy.write_bytes(new_policy)
                    marker.write_bytes(new_grant)
                return stream

            with (private(state / 'timer.lock') as lock, patch.object(learning, 'private_worker_file', enable),
                  patch.object(scheduler, '_standard_timer_allowed', return_value=True),
                  patch.object(scheduler, '_wait_for_idle', side_effect=advance),
                  patch.object(scheduler, '_run_scope', return_value={'reason': 'not_due'}) as ordinary):
                scheduler.serve(case.project, None, os.dup(lock.fileno()))
            self.assertEqual(tree_hash(case.skill), before)
            ordinary.assert_called_once()
            self.assertEqual(2, scheduler.policy(ordinary.call_args.args[1])['idle_minutes'])

    def test_revocation_recovers_an_ordinary_revision_with_committed_wal_frames(self):
        with self._ordinary_revision_scope() as case:
            case.db.commit()
            self.assertEqual(case.db.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
            attempt, before, after = self.ordinary_revision(case)
            case.policy['automation']['permissions']['background'] = False
            write_json(case.project / learning.CONFIG, case.policy)
            state = case.config['state']
            self.assertGreater((state / 'journal.sqlite-wal').stat().st_size, 32)

            def files():
                return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in state.glob('journal.sqlite*')}

            original = files()
            self.assertEqual(scheduler.tick(dry_run=True)['scopes'][0]['reason'],
                             'live_wal_read_only_snapshot_unavailable')
            self.assertEqual(files(), original)
            self.assertEqual(tree_hash(case.skill), after)
            self.assertEqual(scheduler.tick()['scopes'][0]['reason'], 'publication_rolled_back')
            self.assertEqual(tree_hash(case.skill), before)
            self.assertEqual(read_json(attempt / 'report.json')['status'], 'blocked')
            self.assertEqual(scheduler.tick()['scopes'][0]['reason'], 'policy_unavailable_or_disabled')

    def test_scoped_publication_requires_current_revision_approval(self):
        for restriction in ('unchanged', 'auto_apply', 'exclude'):
            with self.subTest(restriction=restriction), self._ordinary_revision_scope() as case:
                attempt, before, after = self.ordinary_revision(case)
                if restriction != 'unchanged':
                    if restriction == 'exclude':
                        case.policy['exclude'] = [case.skill.name]
                    else:
                        case.policy['skills'] = {case.skill.name: {'auto_apply': False}}
                    write_json(case.project / learning.CONFIG, case.policy)
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(learning.main(['enable', str(case.project)]), 0)
                current = scheduler._load(case.project, None)
                self.assertTrue(scheduler._publication_enabled(current))
                if restriction == 'unchanged':
                    self.assertIn(case.skill.name, current['skills'])
                    for dry_run in (True, False):
                        self.assertEqual(scheduler.tick(dry_run=dry_run)['scopes'][0]['reason'], 'idle_wait')
                    self.assertEqual(tree_hash(case.skill), after)
                    self.assertEqual(case.db.execute('SELECT status FROM revisions').fetchone()[0], 'running')
                    continue
                self.assertNotEqual(case.config['fingerprint'], current['fingerprint'])
                self.assertEqual(scheduler.tick(dry_run=True)['scopes'][0]['reason'],
                                 'would_check_publication_recovery')
                self.assertEqual(tree_hash(case.skill), after)
                self.assertEqual(scheduler.tick()['scopes'][0]['reason'], 'publication_rolled_back')
                self.assertEqual(tree_hash(case.skill), before)
                self.assertEqual(read_json(attempt / 'report.json')['status'], 'blocked')
                self.assertEqual(scheduler.tick()['scopes'][0]['reason'], 'idle_wait')
                self.assertEqual(case.calls, [])

    def test_owner_edit_after_scoped_revocation_keeps_other_work_eligible(self):
        from scripts import learning_after_turn

        for restriction in ('auto_apply', 'exclude', 'moved'):
            with self.subTest(restriction=restriction), self._ordinary_revision_scope() as case:
                attempt, _, _ = self.ordinary_revision(case)
                (case.skill / 'owner.txt').write_text('Keep my edit.\n')
                target = case.skill
                if restriction == 'moved':
                    target = case.project / 'owner-copy'
                    case.skill.rename(target)
                edited = tree_hash(target)
                if restriction in ('exclude', 'moved'):
                    case.policy['exclude'] = [case.skill.name]
                else:
                    case.policy['skills'] = {case.skill.name: {'auto_apply': False}}
                case.policy['automation']['scheduler']['drain_queue'] = True
                write_json(case.project / learning.CONFIG, case.policy)
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(learning.main(['enable', str(case.project)]), 0)
                current = scheduler._load(case.project, None)
                self.assertTrue(scheduler._publication_enabled(current))
                learning_after_turn.ensure_schema(case.db)
                stamp = scheduler._timestamp(time.time()).isoformat()
                case.db.execute(
                    "INSERT INTO after_turn_queue(witness,topic,row_ids,source_harness,source_session,"
                    "source_turn,created_at,updated_at) VALUES('completed-activity:other','other','[]','codex','a','1',?,?)",
                    (stamp, stamp),
                )
                case.db.commit()
                scheduler._note_activity(current)
                with (patch.object(learning, 'wake', return_value=object()) as wake,
                      patch.object(scheduler.time, 'time', return_value=time.time() + 120)):
                    result = scheduler.tick()['scopes'][0]
                self.assertEqual(result['reason'], 'started')
                self.assertEqual(result['publication_recovery'], 'publication_recovery_blocked')
                wake.assert_called_once_with(current, scheduler=True)
                self.assertEqual(tree_hash(target), edited)
                if restriction == 'moved':
                    self.assertFalse(case.skill.exists())
                self.assertFalse((attempt / 'catalog-rollback.json').exists())
                self.assertEqual(case.db.execute('SELECT status FROM revisions').fetchone()[0], 'running')

    def test_revocation_recovers_an_interrupted_ordinary_revision(self):
        for scenario in ('restore', 'before-exchange', 'owner-edit', 'owner-replacement', 'ambiguous',
                         'receipt-link', 'rollback-interrupted'):
            with self.subTest(scenario=scenario), self._ordinary_revision_scope() as case:
                before_swap = scenario == 'before-exchange'
                attempt, before, after = self.ordinary_revision(case, before_swap=before_swap)
                record = read_json(attempt / 'promotion.json')
                if scenario == 'owner-edit':
                    (case.skill / 'owner-edit.txt').write_text('An owner edit after the crash.\n')
                elif scenario == 'owner-replacement':
                    prior = case.skill.with_name('before-owner-replacement')
                    case.skill.rename(prior)
                    shutil.copytree(prior, case.skill)
                    self.assertEqual(tree_hash(case.skill), after)
                elif scenario == 'ambiguous':
                    record.pop('directory_identity')
                    write_json(attempt / 'promotion.json', record)
                elif scenario == 'receipt-link':
                    outside = case.project.parent / 'external-receipt.json'
                    (attempt / 'promotion.json').rename(outside)
                    (attempt / 'promotion.json').symlink_to(outside)
                    receipt_bytes = outside.read_bytes()
                elif scenario == 'rollback-interrupted':
                    learning_promotion.rollback(case.skill, record, case.config['state'],
                                                require_directory_identity=True,
                                                record_path=attempt / 'catalog-rollback.json')
                active_hash = tree_hash(case.skill)
                active_inode = case.skill.stat().st_ino
                case.policy['automation']['permissions']['background'] = False
                write_json(case.project / learning.CONFIG, case.policy)
                self.assertIsNone(scheduler._load(case.project, None))

                def check_tick(expected, *, dry_run=False):
                    result = scheduler.tick(dry_run=dry_run)
                    self.assertEqual([scope['reason'] for scope in result['scopes']], [expected], result)

                def journal_files():
                    return {path.name: (path.stat().st_mtime_ns, path.read_bytes())
                            for path in case.config['state'].glob('journal.sqlite*')}

                unchanged_journal = journal_files()
                check_tick('would_check_publication_recovery', dry_run=True)
                self.assertEqual(journal_files(), unchanged_journal)
                self.assertEqual(tree_hash(case.skill), active_hash)
                if scenario in {'owner-edit', 'owner-replacement', 'ambiguous', 'receipt-link'}:
                    check_tick('publication_recovery_blocked')
                    check_tick('publication_recovery_blocked')
                    self.assertEqual(tree_hash(case.skill), active_hash)
                    self.assertEqual(case.skill.stat().st_ino, active_inode)
                    self.assertEqual(journal_files(), unchanged_journal)
                    if scenario == 'receipt-link':
                        self.assertEqual(outside.read_bytes(), receipt_bytes)
                    status = 'running'
                else:
                    check_tick('publication_recovery_cleared' if before_swap else 'publication_rolled_back')
                    check_tick('policy_unavailable_or_disabled')
                    self.assertEqual(tree_hash(case.skill), before)
                    status = 'blocked'
                self.assertEqual([tuple(row) for row in case.db.execute('SELECT id,status FROM revisions')],
                                 [(1, status)])
                self.assertEqual(case.db.execute('SELECT COUNT(*) FROM protected_session_cases').fetchone()[0], 0)

    def test_catalog_success_after_revocation_does_not_confirm_the_revision(self):
        from contextlib import nullcontext
        from scripts import learning_candidates, learning_worker

        for scenario in ('approval-marker', 'policy', 'owner-replacement'):
            with self.subTest(scenario=scenario), self._ordinary_revision_scope() as case:
                attempt, before, after = self.ordinary_revision(case)
                report = read_json(attempt / 'report.json')
                report.update(status='verifying_catalog', promotion=read_json(attempt / 'promotion.json'))
                name = case.skill.name
                settings = {**case.config['skills'][name], 'harnesses': case.config['automation']['harnesses']}
                intent = read_json(attempt / 'activation-intent.json')
                intent['protected_cases'] = [{'id': 'protected', 'group': 'fixture', 'protect': True}]
                write_json(attempt / 'activation-intent.json', intent)
                prior = case.skill.with_name('before-owner-replacement')

                def probe(path, **_kwargs):
                    if scenario == 'approval-marker':
                        (case.config['state'] / 'enabled').unlink()
                    elif scenario == 'policy':
                        case.policy['automation']['permissions']['publication'] = False
                        write_json(case.project / learning.CONFIG, case.policy)
                        with redirect_stdout(io.StringIO()):
                            self.assertEqual(learning.main(['enable', str(case.project)]), 0)
                    else:
                        case.skill.rename(prior)
                        shutil.copytree(prior, case.skill)
                    return {'harness': 'codex', 'path': str(path), 'hash': after, 'enabled': True}

                outcome = (self.assertRaisesRegex(ValueError, 'rollback_identity_mismatch')
                           if scenario == 'owner-replacement' else nullcontext())
                with patch.object(learning_candidates, 'native_catalog_probe', return_value=probe) as catalog, outcome:
                    learning_worker.finish_scheduled_promotion(
                        case.config, settings, case.skill, report, attempt, db=case.db, name=name)

                catalog.assert_called_once()
                self.assertTrue(report['catalogs']['codex']['verified'])
                self.assertEqual(report['status'], 'blocked')
                self.assertEqual(case.db.execute('SELECT COUNT(*) FROM protected_session_cases').fetchone()[0], 0)
                if scenario == 'owner-replacement':
                    self.assertNotEqual(case.skill.stat().st_ino, prior.stat().st_ino)
                    self.assertEqual(tree_hash(case.skill), after)
                    self.assertFalse((attempt / 'catalog-rollback.json').exists())
                else:
                    self.assertEqual(tree_hash(case.skill), before)
                    self.assertTrue((attempt / 'catalog-rollback.json').is_file())

    def test_revoked_linked_revision_is_recovered_by_the_linked_handler_only(self):
        self._revoked_linked_revision(exclude=False)

    def test_removed_linked_revision_with_other_publication_allowed(self):
        self._revoked_linked_revision(exclude=True)

    def test_removed_linked_revision_with_an_owner_edit_allows_unrelated_work(self):
        for edit in ('content', 'replacement'):
            with self.subTest(edit=edit):
                self._revoked_linked_revision(exclude=True, edit=edit)

    def _revoked_linked_revision(self, *, exclude, edit=None):
        from hashlib import sha256
        from scripts.learning_linked_publication import AUTO_APPLY

        with self._ordinary_revision_scope() as case:
            state = case.config['state']
            source = case.project.parent / 'linked' / case.skill.name
            source.parent.mkdir()
            case.skill.rename(source)
            case.skill.symlink_to(source, target_is_directory=True)
            attempt, before, _after = self.ordinary_revision(case)
            report = read_json(attempt / 'report.json')
            report['source'] = str(case.skill)
            report['linked_source'] = True
            write_json(attempt / 'report.json', report)
            intent = read_json(attempt / 'activation-intent.json')
            intent['auto_apply'] = False
            write_json(attempt / 'activation-intent.json', intent)
            promotion = read_json(attempt / 'promotion.json')
            proposal = attempt / 'proposal.json'
            learning_promotion.write_recovery_record(proposal, {
                'mode': AUTO_APPLY, 'skill': case.skill.name, 'alias': str(case.skill.relative_to(case.project)),
                'source': str(source), 'source_hash': before, 'candidate_hash': promotion['after_hash'],
                'source_modes': promotion['before_modes'], 'candidate_modes': promotion['after_modes'],
            })
            marker = state / 'linked-pending.json'
            learning_promotion.write_recovery_record(marker, {
                'root': str(case.project), 'source': str(source),
                'record': attempt.relative_to(state).as_posix(), 'proposal_sha256': sha256(proposal.read_bytes()).hexdigest(),
            })
            if exclude:
                case.policy['exclude'] = [case.skill.name]
                write_json(case.project / learning.CONFIG, case.policy)
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(learning.main(['enable', str(case.project)]), 0)
                self.assertTrue(scheduler._publication_enabled(scheduler._load(case.project, None)))
            else:
                (state / 'enabled').unlink()

            if edit:
                from scripts.learning_experience_publish import recover_interrupted

                if edit == 'content':
                    (source / 'owner.txt').write_text('Keep my edit.\n')
                else:
                    prior = source.with_name('before-owner-replacement')
                    source.rename(prior)
                    shutil.copytree(prior, source)
                edited = tree_hash(source), source.stat().st_ino
                saved_marker = marker.read_bytes()
                current = scheduler._load(case.project, None)
                scheduler._note_activity(current)
                with (patch.object(learning, 'wake', return_value=object()) as wake,
                      patch.object(scheduler.time, 'time', return_value=time.time() + 120),
                      patch.object(scheduler, 'ready', side_effect=[True, False])):
                    first = scheduler.tick()['scopes'][0]
                    self.assertEqual(first['reason'], 'started')
                    self.assertEqual(first['publication_recovery'], 'publication_recovery_blocked')
                    wake.assert_called_once_with(current, scheduler=True)
                    self.assertEqual(recover_interrupted(current), [])
                    self.assertEqual(scheduler.tick()['scopes'][0]['reason'], 'not_due')
                    wake.assert_called_once()
                self.assertEqual(marker.read_bytes(), saved_marker)
                self.assertEqual((tree_hash(source), source.stat().st_ino), edited)
                self.assertFalse((attempt / 'publication.json').exists())
                return

            first = scheduler.tick()
            self.assertEqual(tree_hash(source), before)
            self.assertFalse(marker.exists())
            self.assertEqual(read_json(attempt / 'publication.json')['status'], 'blocked')
            self.assertEqual([scope['reason'] for scope in first['scopes']], ['publication_rolled_back'])
            second = scheduler.tick()
            expected = 'idle_wait' if exclude else 'policy_unavailable_or_disabled'
            self.assertEqual([scope['reason'] for scope in second['scopes']], [expected])
            self.assertEqual(case.db.execute('SELECT status FROM revisions').fetchone()[0], 'running')

            publication = read_json(attempt / 'publication.json')
            publication['rollback']['after_hash'] = 'mismatched-receipt'
            learning_promotion.write_recovery_record(attempt / 'publication.json', publication)
            blocked = scheduler.tick()
            self.assertEqual([scope['reason'] for scope in blocked['scopes']], ['publication_recovery_blocked'])
            self.assertEqual(tree_hash(source), before)

    @contextmanager
    def _ordinary_revision_scope(self):
        case = fixtures.TaskReviewTests()
        try:
            case.setUp()
            with (patch.dict(os.environ, {'HOME': str(case.project.parent)}),
                  patch.object(scheduler, '_launchagent_active', return_value=False),
                  patch.object(learning, 'wake', side_effect=AssertionError('Recovery must not start a worker')),
                  patch('scripts.learning_worker.run_model', side_effect=AssertionError('Recovery must not run a model'))):
                case.policy['automation'].update(
                    scheduler={'idle_minutes': 1}, periodic_review={'enabled': False},
                    permissions={'capture': True, 'background': True, 'publication': True, 'comparison': True},
                    ab_before_apply=True,
                )
                case.enable(existing=True)
                scheduler._note_activity(case.config)
                yield case
        finally:
            case.doCleanups()


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--fixture-worker':
        sys.exit(fixture_worker(sys.argv[2], sys.argv[3:]))
    unittest.main(verbosity=2)
