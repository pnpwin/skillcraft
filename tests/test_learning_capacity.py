"""Scheduling decisions for the same workload with different local histories."""
import json
from unittest import TestCase
from unittest.mock import patch

from scripts import learning, learning_priority as priority, learning_scheduler as scheduler
from scripts import learning_timing as clock, learning_timing_store as store
from tests import test_learning_scheduler as fixture


class AdaptiveSchedulerTests(TestCase):
    def setUp(self):
        self.f = fixture.SchedulerTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.enterContext(patch.object(clock, 'boot_id', return_value='1' * 64))
        self.ms = self.enterContext(patch.object(clock, 'now_ms', return_value=33000))
        self.shared = [self.project(n) for n in ('a', 'b', 'c')]
        self.other = self.project('independent', provider='other')
        scheduler.tick()
        self.advance(61)

    def advance(self, seconds):
        self.f.now += seconds
        self.ms.return_value += round(seconds * 1000)

    def project(self, name, provider='shared'):
        config = self.f.config(name)
        config['sources'] = ['sessions']
        config['automation']['harnesses'] = {'hermes': {'model': provider + ':test'}}
        self.f.journal(config)
        scheduler.register(config)
        return config

    def history(self, *, end=91000, throttle=False, timeout=False):
        with learning.connection(self.shared[0]) as db:
            store._expire_with(db, 'after')
            for i, (start, finish) in enumerate([(1000, 2000), (3000, 4000), (5000, 6000),
                                                  (90000, end), (90500, 93000)]):
                background = i == 4
                sample = dict(kind='background' if background else 'foreground', client='hermes',
                              operation='reflect' if background else 'turn', resource=store._tag('provider', 'shared'),
                              model=store._tag('model', 'test'), input_tokens=100, output_tokens=20, start_ms=start,
                              end_ms=finish, clock='monotonic', boot=clock.boot_id(), retries=0, admitted=True,
                              throttled=background and throttle, outcome='timeout' if background and timeout else 'completed')
                attempt = None if background else 'obs' + str(i)
                if attempt:
                    db.execute("INSERT INTO outcome_attempts (id,task,ordinal,turn_id,client,origin,state,tool_calls,skipped) "
                               "VALUES(?, 'task',?, ?,'hermes','live','completed',0,0)", (attempt, i, str(i)))
                db.execute("INSERT INTO request_timings VALUES(?,?,?,?,?)",
                           ('sample' + str(i), attempt, 'after' if background else 'turn',
                            1 if background else None, store._encode(sample)))

    def tick(self, *, dry=False):
        scopes = scheduler.tick(dry_run=dry)['scopes']
        by_root = {s['root']: s for s in scopes}
        independent = by_root[str(self.other['root'])]
        self.assertEqual(independent['reason'], 'would_start' if dry else 'started')
        shared = [by_root[str(c['root'])] for c in self.shared]
        for row in shared:
            self.assertNotIn(store._tag('provider', 'shared'), json.dumps(row))
        return shared

    def test_expansion_requires_healthy_measurements_in_the_current_enrollment(self):
        self.assertEqual(['would_start', 'tick_capacity', 'tick_capacity'], [r['reason'] for r in self.tick(dry=True)])
        self.history()
        before = scheduler.registry.read()
        preview = self.tick(dry=True)
        self.assertEqual(scheduler.registry.read(), before)
        self.assertEqual([r['reason'] for r in preview], ['would_start', 'would_start', 'tick_capacity'])
        self.assertEqual([r['provider_limit'] for r in preview], [2, 2, 2])
        self.assertEqual([r['reason'] for r in self.tick()], ['started', 'started', 'tick_capacity'])
        # A fresh enrollment check must drop the old signal on withdrawal.
        self.shared[0]['learning_permissions'] = {'capture': False}
        self.assertEqual(sum(r['reason'] == 'would_start' for r in self.tick(dry=True)), 1)

    def test_throttling_waits_without_sliding_and_without_blocking_an_independent_provider(self):
        self.history(throttle=True)
        held = self.tick()
        self.assertTrue(all(r['reason'] == 'provider_throttled' for r in held), held)
        self.assertEqual(scheduler.status(self.shared[1])['resume_when'], 'provider_recheck')
        self.advance(20)
        self.assertEqual(held[0]['next_due_at'], self.tick()[0]['next_due_at'])
        self.advance(40)
        self.assertEqual(sum(r['reason'] == 'started' for r in self.tick()), 1)

    def test_recent_timeout_holds_new_launches_and_recovers(self):
        self.history(timeout=True)
        self.assertTrue(all(r['reason'] == 'provider_failure' for r in self.tick()))
        self.advance(61)
        self.assertEqual(sum(r['reason'] == 'started' for r in self.tick()), 1)

    def test_slow_interactive_turn_defers_until_capacity_recovers(self):
        self.history(end=94000)
        held = self.tick()
        self.assertEqual(held[0]['reason'], 'foreground_slowdown')
        self.assertTrue(all(r['provider_limit'] == 1 for r in held))
        self.advance(4)
        self.assertEqual(sum(r['reason'] == 'started' for r in self.tick()), 1)

    def test_a_running_worker_cannot_supply_history_after_capture_is_revoked(self):
        from scripts.learning_capacity_signals import Signals

        config = self.shared[0]
        identity = scheduler.registry.scope(config)
        records = {scheduler.registry.key(identity): identity}
        signals = Signals()
        with patch.object(signals, 'observe') as history:
            priority.foreground(records=records, current=config, signals=signals)
            history.assert_called_once()
            history.reset_mock()
            self.f.configs[config['root'], None] = {**config, 'learning_permissions': {'capture': False}}
            priority.foreground(records=records, current=config, signals=signals)
            history.assert_not_called()

    def test_a_live_receipt_still_has_priority_over_extra_capacity(self):
        self.history()
        with patch.object(priority, 'foreground', return_value={store._tag('provider', 'shared')}):
            self.assertTrue(all(r['reason'] == 'foreground_active' for r in self.tick()))
