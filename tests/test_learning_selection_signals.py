"""Selection diagnostics do not grant publication or outcome credit."""

import json
import os
import unittest
from unittest.mock import patch

from scripts import learning
from scripts.learning_journal import status
from tests import test_learning_outcome_journal as journal


class SelectionSignals(unittest.TestCase):
    def setUp(self):
        self.f = journal.JournalTest()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.one = self.f.loaded[0]

    def capture(self, key, *, prompt='Summarize purchases by customer.', target=None, loaded=(),
                client='codex_cli', session='session', available=('one', 'two'), **facts):
        harness = 'opencode' if client == 'opencode' else 'codex'
        args = self.f.project, harness, session, key
        user = learning.observe(*args, 'user', prompt, [], target_turn=target, defer_feedback=True)
        assistant = learning.observe(
            *args, 'assistant', 'A synthetic answer.', loaded, tool_events=[],
            capture_facts={'journal': {'client': client, 'reads': list(loaded)},
                           'available': list(available), **facts})
        self.assertEqual(user, assistant)

    def fix(self, *, loaded=(), target='work', **kwargs):
        self.capture('fix', prompt='Fix the output.', target=target, loaded=loaded, **kwargs)

    def confirm(self, target='fix', **kwargs):
        self.capture('ok', prompt='I verified it works.', target=target, **kwargs)

    def report(self):
        return self.f.report()['selection']

    def test_confirmed_correction_is_a_lead_not_a_failed_description(self):
        self.capture('work')
        self.fix(loaded=[self.one])
        self.assertEqual(self.report()['signals'], [])
        self.confirm()
        self.confirm()
        report = self.f.report()
        self.assertEqual(report['first_pass'], 0)
        self.assertEqual(report['selection']['possible_misses'], 1)
        self.assertEqual(report['selection']['signals'], [
            {'client': 'codex_cli', 'skill': 'one', 'version': self.one['snapshot_hash'],
             'visibility': 'unknown', 'basis': 'correction_added_read', 'count': 1}])
        self.assertNotIn('purchases', json.dumps(report['selection']))
        with learning.connection(self.f.config) as db:
            self.assertFalse(status(db, {**self.f.config, 'excluded_skills': ['one']})['selection']['signals'])
            db.execute("DELETE FROM messages WHERE turn='ok'")
            self.assertFalse(status(db, self.f.config)['selection']['signals'])

    def test_dropped_read_is_not_proof_of_nonuse(self):
        self.capture('work', loaded=[self.one])
        self.fix()
        self.confirm()
        selection = self.report()
        self.assertEqual((selection['possible_misses'], selection['possible_false_triggers']), (0, 1))
        self.assertEqual(selection['signals'][0]['basis'], 'correction_dropped_read')
        self.capture('late', prompt='Fix the output again.', target='fix')
        self.assertFalse(self.report()['signals'])

    def test_same_version_used_after_correction_is_not_a_selection_change(self):
        self.capture('work', loaded=[self.one])
        self.fix(loaded=[self.one])
        self.confirm()
        self.assertFalse(self.report()['signals'])

    def test_a_frozen_read_without_a_current_binding_is_not_a_miss(self):
        self.capture('work', journal={'client': 'codex_cli', 'reads': [self.one]})
        self.fix(loaded=[self.one])
        self.confirm()
        self.assertFalse(self.report()['signals'])

    def test_confirmation_from_a_different_profile_is_not_a_verdict_here(self):
        self.capture('work')
        self.fix(loaded=[self.one])
        with patch.dict(os.environ, {'CODEX_HOME': str(self.f.home / 'elsewhere')}):
            self.confirm()
        self.assertFalse(self.report()['signals'])

    def test_missing_reviewer_inventory_cannot_bypass_the_profile_match(self):
        self.capture('work')
        self.fix(loaded=[self.one])
        with patch.dict(os.environ, {'CODEX_HOME': str(self.f.home / 'elsewhere')}):
            self.confirm(available=[])
        self.assertFalse(self.report()['signals'])

    def test_losing_the_reviewer_facts_does_not_expand_a_confirmation(self):
        self.capture('work')
        self.fix(loaded=[self.one])
        self.confirm()
        with learning.connection(self.f.config) as db:
            db.execute("DELETE FROM observations WHERE kind='turn_facts' AND turn='ok'")
            self.assertFalse(status(db, self.f.config)['selection']['signals'])

    def test_exclude_conflicting_evidence_and_unstable_inventory(self):
        for i, args in enumerate([
            {'journal': {'client': 'codex_cli', 'exclude_candidates': [self.one]}},
            {'available': ['one', 'one']},
        ]):
            self.capture('work', session=str(i), **args)
            self.fix(loaded=[self.one], session=str(i))
            self.confirm(session=str(i))
        self.assertFalse(self.report()['signals'])

    def test_repeated_request_preserves_punctuation_and_requires_prior_confirmation(self):
        self.capture('work', loaded=[self.one], prompt='Calculate 1 + 2.')
        self.capture('early', prompt='Calculate 1 + 2.')
        self.confirm('work')
        self.capture('different', prompt='Calculate 1 - 2.')
        self.capture('invisible', prompt='Calculate 1 + 2.', available=['two'])
        self.capture('desktop', prompt='Calculate 1 + 2.', client='codex_desktop')
        with patch.dict(os.environ, {'CODEX_HOME': str(self.f.home / 'other')}):
            self.capture('elsewhere', prompt='Calculate 1 + 2.')
        self.assertFalse(self.report()['signals'])
        self.capture('again', prompt='Calculate 1 + 2.')
        self.capture('again', prompt='Calculate 1 + 2.')
        self.assertEqual(self.report()['signals'][0]['basis'], 'repeat_without_read')
        self.assertEqual(self.report()['possible_misses'], 1)
        self.capture('late', prompt='Fix the sum.', target='work')
        self.assertFalse(self.report()['signals'])

    def test_unknown_ambiguous_explicit_or_unconfirmed_turns_do_not_earn_signals(self):
        for i, args in enumerate([
            {'loaded': self.f.loaded}, {'loaded': [{'path': self.one['path']}]},
            {'prompt': 'Use $one to summarize.'}, {'explicit_selection': True},
            {'available': ['two']}, {'prompt': 'Summarize with [$one]'}, {'prompt': 'secret=my-value'},
            {'selection_uncertain': True},
        ]):
            session = str(i)
            self.capture('work', session=session, **args)
            self.fix(loaded=[self.one] if 'loaded' not in args else [], session=session)
            self.confirm(session=session)
        self.assertFalse(self.report()['signals'])

    def test_long_request_requires_the_complete_authorized_record(self):
        prompt = 'Item 25 ' * 120
        self.capture('work', prompt=prompt + 'Count them.')
        self.fix(loaded=[self.one])
        self.confirm()
        with learning.connection(self.f.config) as db:
            self.assertEqual(status(db, self.f.config)['selection']['possible_misses'], 1)
            db.execute('DELETE FROM task_prompts')
            self.assertFalse(status(db, self.f.config)['selection']['signals'])

    def test_an_independently_accepted_repeat_retracts_a_possible_miss(self):
        self.capture('work', loaded=[self.one])
        self.confirm('work')
        self.capture('again')
        self.assertEqual(self.report()['possible_misses'], 1)
        self.capture('second-ok', prompt='I verified it works.', target='again')
        self.assertFalse(self.report()['signals'])

    def test_explicit_correction_is_not_implicit_when_the_inventory_is_truncated(self):
        self.capture('work')
        self.capture('fix', prompt='Fix the report with $one.', target='work', loaded=[self.one], available=['two'])
        self.confirm()
        self.assertFalse(self.report()['signals'])

    def test_unidentified_clients_do_not_establish_natural_selection(self):
        self.capture('work', client='codex')
        self.fix(loaded=[self.one], client='codex')
        self.confirm(client='codex')
        self.assertFalse(self.report()['signals'])

    def test_other_client_or_profile_cannot_change_a_selection_signal(self):
        self.capture('work')
        self.fix(loaded=[self.one])
        self.confirm()
        self.capture('first', session='two', loaded=[self.one])
        self.confirm('first', session='two')
        self.capture('repeat', session='two')
        expected = self.report()['signals']
        self.assertEqual(len(expected), 2)
        self.capture('foreign', client='codex_desktop', prompt='Fix the report.', target='fix',
                     loaded=self.f.loaded)
        with patch.dict(os.environ, {'CODEX_HOME': str(self.f.home / 'elsewhere')}):
            self.capture('foreign', session='two', prompt='Fix the report.', target='first', loaded=self.f.loaded)
        self.assertEqual(self.report()['signals'], expected)

    def test_incomplete_correction_cannot_restore_an_old_confirmation(self):
        for session in ('lost', 'empty'):
            self.capture('work', session=session, loaded=[self.one])
            self.confirm('work', session=session)
            self.capture('again', session=session)
            self.capture('late', session=session, prompt='Fix the report.', target='work',
                         available=['one'] if session == 'lost' else [])
        with learning.connection(self.f.config) as db:
            db.execute("DELETE FROM observations WHERE turn='late' AND kind='turn_facts'")
            self.assertFalse(status(db, self.f.config)['selection']['signals'])

    def test_uncertain_confirmation_cannot_supply_a_selection_verdict(self):
        self.capture('work')
        self.fix(loaded=[self.one])
        self.confirm(selection_uncertain=True)
        self.assertFalse(self.report()['signals'])

    def test_child_turns_cannot_reconfirm_legacy_evidence_or_inflate_coverage(self):
        self.capture('work')
        self.fix(loaded=[self.one])
        with learning.connection(self.f.config) as db:
            db.execute("UPDATE observations SET details=json_remove(details,'$.selection_profile') "
                       "WHERE kind='turn_facts'")
        self.confirm(selection_uncertain=True, available=[])
        self.capture('child', selection_uncertain=True)
        report = self.report()
        self.assertFalse(report['signals'])
        self.assertEqual(report['observed_turns'], 2)
        self.assertEqual(report['descriptions']['unknown'], 4)

    def test_no_coverage_from_a_non_root_turn(self):
        self.capture('child', selection_uncertain=True)
        self.assertEqual(self.report()['observed_turns'], 0)
        self.assertEqual(self.report()['descriptions']['unknown'], 0)

    def test_only_the_directly_confirmed_transition_in_a_chain_counts(self):
        self.capture('work')
        self.fix()
        self.capture('final', prompt='Fix the sum.', target='fix', loaded=[self.one])
        self.confirm('final')
        self.assertEqual(self.report()['possible_misses'], 1)

    def test_currency_in_a_request_is_not_a_skill_command(self):
        self.capture('work', prompt='Total purchases over $50 by customer.')
        self.fix(loaded=[self.one])
        self.confirm()
        self.assertEqual(self.report()['possible_misses'], 1)

    def test_visibility_uses_only_the_enrolled_source_and_observed_version(self):
        for i, (state, override) in enumerate([
            ('shown', {}), ('hidden', {}), ('shown', {'path': '/not-enrolled/one/SKILL.md'}),
            ('shown', {'snapshot_hash': 'f' * 64}), ('untrusted', {}),
        ]):
            session = str(i)
            self.capture('work', session=session, description_visibility=[
                dict(self.one, state=state, arbitrary='private text', **override)])
            self.fix(loaded=[self.one], session=session)
            self.confirm(session=session)
        selection = self.report()
        self.assertEqual(selection['visibility_gaps'], 1)
        self.assertEqual({row['visibility']: row['count'] for row in selection['signals']},
                         {'shown': 1, 'hidden': 1, 'unknown': 2})
        self.assertEqual(selection['possible_misses'], 3)
        with learning.connection(self.f.config) as db:
            facts = ''.join(r[0] for r in db.execute("SELECT details FROM observations WHERE kind='turn_facts'"))
        for raw in ('private text', 'not-enrolled', self.one['path'], 'untrusted'):
            self.assertNotIn(raw, facts)
