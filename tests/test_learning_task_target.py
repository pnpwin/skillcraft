import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests import test_learning_task_review
from scripts import learning, learning_after_turn, learning_observations, learning_reflection, learning_retries
from scripts import learning_task_target, runtime
from scripts.utils import tree_hash, write_json


def protect(f, text):
    case = dict(id='sample-report', group='held', prompt=text, protect=True)
    learning_observations.save_protected_cases(f.db, f.skill.name, 'v1', [case])


class MissingContextTests(unittest.TestCase):
    def run_unbound(self, *, change=None, second='draft', first='draft', reconsider=True, apply=True,
                    early_limit=None, read_only=False, first_fields=None,
                    description='Process ledger transfers.', extra='', before_send=None):
        f = test_learning_task_review.TaskReviewTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.skill = f.skill.with_name('ledger-guide')
        f.old = 'List each current holder.'
        f.document = lambda body: f'---\nname: ledger-guide\ndescription: {description}\n---\n{body}\n{extra}'
        f.policy.update(selection='explicit', skills={f.skill.name: {'source': str(f.skill.relative_to(f.project))}})
        f.policy['automation'].update(create=False, auto_apply=apply)
        if not reconsider:
            f.policy['automation']['continuous_learning'] = {'reconsider_on_new_evidence': False}
        f.enable(existing=True, case_name=f.skill.name)
        for label in ('west', 'east', 'north'):
            f.capture(label)
        path = f.skill / 'SKILL.md'
        if read_only:
            path.chmod(0o444)
        before = path.read_text()
        calls = []

        def propose(prompt, output, model, **kwargs):
            if before_send:
                before_send(f, output.name)
                runtime.require_model_consent()
            payload, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])
            turns = payload['turns']
            self.assertTrue(kwargs['text_only'])
            self.assertNotIn('supplied ledger: held.', prompt)
            self.assertEqual(len(turns), 3)
            self.assertFalse(any(t.get('skill') for t in turns))
            entry, = [e for e in payload['catalog'] if e['name'] == f.skill.name]
            full = any(skill.get('complete') for skill in entry['skills'])
            calls.append((output.name, full))
            if len(calls) == 1:
                if change:
                    change(path)
            else:
                self.assertEqual(payload['eligible_targets'], [f.skill.name])
                self.assertEqual(len(payload['catalog']), 1)
                self.assertIn(f.old, prompt)
                self.assertNotIn('UNVERIFIED', prompt)
                self.assertLessEqual(kwargs['timeout'], 180)
                if second == 'failed':
                    return {'status': 'failed'}
            answer = dict(decision=first if len(calls) == 1 else 'draft', matches=[f.skill.name],
                          source_ids=[t['id'] for t in turns], name='', skill_md='',
                          reason='The last transfer resolves owner conflicts.', rule=f.step,
                          applies_when='When reporting owners from a ledger.',
                          old_text=f.old if full else '', new_text=f.old + ' ' + f.step if full else 'UNVERIFIED',
                          examples=[dict(id=t['id'], input=t['request'].split(': ')[-1].rstrip('.'),
                                         result='The report matched the ledger.', failure='') for t in turns])
            if len(calls) > 1:
                if callable(second):
                    second(answer, path)
                else:
                    answer['decision'] = second
            elif first_fields:
                answer.update(first_fields)
            if len(calls) == 1:
                f.first_decision = (prompt, answer)
            output.mkdir(parents=True)
            write_json(output / 'response.txt', answer)
            return {'status': 'completed'}

        def batch():
            with patch('scripts.runtime.run_model', side_effect=propose):
                f.batch()

        if early_limit is None:
            batch()
        else:
            reflect = learning_reflection.reflect

            def early(*args, **kwargs):
                return reflect(*args, **{**kwargs, 'early_witness': 'completed-activity:sample'})

            with (patch.object(learning_reflection, 'reflect', side_effect=early),
                  patch.object(learning_after_turn, 'MAX_ATTEMPTS_PER_WINDOW', early_limit)):
                batch()
        return f, calls, before, path.read_text()

    def test_compare_body_lookup_on_the_same_tasks_and_skill(self):
        catalog = learning_reflection._catalog

        def stop_after_first(*args, **kwargs):
            result = catalog(*args, **kwargs)
            # Keep the actual first catalog, but discard eligibility to fetch an omitted body.
            if kwargs.get('task_gaps') is not None:
                kwargs['task_gaps'].clear()
            return result

        def include_immediately(*args, **kwargs):
            return catalog(*args, **{**kwargs, 'preferred': ('ledger-guide',)})

        with patch.object(learning_reflection, '_catalog', stop_after_first):
            first, calls, original, unchanged = self.run_unbound()
        self.assertEqual(calls, [('reflector', False)])
        self.assertEqual(unchanged, original)
        self.assertFalse(first.calls)

        with patch.object(learning_reflection, '_catalog', include_immediately):
            full, calls, before, edited = self.run_unbound()
        self.assertEqual(calls, [('reflector', True)])
        self.assertEqual(before, original)
        self.assertEqual(edited, original.replace(full.old, full.old + ' ' + full.step))

        focused, calls, before, after = self.run_unbound()
        self.assertEqual(focused.first_decision, first.first_decision)
        self.assertEqual(calls, [('reflector', False), ('reflector-target', True)])
        self.assertEqual((before, after), (original, edited))
        for fixture in (focused, full):
            self.assertEqual(fixture.calls, ['review', 'catalog'])
            self.assertEqual(fixture.lesson()['verification_status'], 'applied_checked')

    def test_omitted_body_and_no_named_target_do_not_authorize_lookup(self):
        f, calls, before, after = self.run_unbound(first_fields={'matches': [], 'new_text': ''})
        self.assertEqual(calls, [('reflector', False)])
        self.assertEqual(before, after)
        self.assertFalse(f.calls)
        self.assertFalse(learning.staged_candidates(f.config['state']))

    def test_redundant_name_on_one_omitted_target_preserves_fresh_review(self):
        skill = 'ledger-guide'
        for first, second in ((skill, ''), ('', skill), (skill, skill)):
            with self.subTest(first=first, second=second):
                f, calls, before, after = self.run_unbound(
                    first_fields={'name': first}, second=lambda reply, _: reply.update(name=second))
                self.assertEqual(calls, [('reflector', False), ('reflector-target', True)])
                self.assertEqual(after, before.replace(f.old, f.old + ' ' + f.step))
                self.assertEqual(f.calls, ['review', 'catalog'])
                self.assertEqual(f.lesson()['verification_status'], 'applied_checked')

    def test_redundant_name_does_not_replace_permission_or_hide_creation(self):
        for fields, permitted in (({'name': 'other-skill'}, True),
                                  ({'name': 'ledger-guide', 'skill_md': 'Create a skill.'}, True),
                                  ({'name': 'ledger-guide'}, False)):
            with self.subTest(fields=fields, permitted=permitted):
                f, calls, before, after = self.run_unbound(first_fields=fields, reconsider=permitted)
                self.assertEqual(calls, [('reflector', False)])
                self.assertEqual(before, after)
                self.assertFalse(f.calls)
                self.assertFalse(learning.staged_candidates(f.config['state']))

    def test_suggested_local_skill_gets_one_fresh_decision_and_checked_edit(self):
        f, calls, before, after = self.run_unbound()
        self.assertEqual(calls, [('reflector', False), ('reflector-target', True)])
        self.assertEqual(after, before.replace(f.old, f.old + ' ' + f.step))
        self.assertEqual(f.calls, ['review', 'catalog'])
        record, = learning.staged_candidates(f.config['state'])
        self.assertEqual(record['status'], 'applied_checked')
        self.assertEqual(record['source_hash'], f.lesson()['before_version'])
        self.assertEqual(tree_hash(f.skill), f.lesson()['candidate_version'])
        self.assertEqual(len(f.lesson()['task_results']), 3)

    def test_already_covered_irrelevant_and_conflicting_tasks_stay_unchanged(self):
        for decision, status in (('skip', 'nothing_to_save'), ('conflict', 'needs_review')):
            with self.subTest(decision=decision):
                f, calls, before, after = self.run_unbound(second=decision)
                self.assertEqual(len(calls), 2)
                self.assertEqual(f.lesson()['status'], status)
                self.assertIsNone(f.lesson()['candidate_id'])
                self.assertEqual(before, after)
                self.assertFalse(f.calls)

    def test_no_fallback_to_first_draft_on_unusable_second_response(self):
        for second in ('failed', lambda reply, path: reply.update(old_text='Missing quote'),
                       lambda reply, path: reply.update(name='other-skill'),
                       lambda reply, path: reply.update(matches=['ledger-guide', 'ledger-guide']),
                       lambda reply, path: reply.update(name='ledger-guide', skill_md='Create instead'),
                       lambda reply, path: reply.update(matches=[]),
                       lambda reply, path: reply.update(skill_md='Create instead')):
            with self.subTest(second=second):
                f, calls, before, after = self.run_unbound(second=second)
                self.assertEqual(len(calls), 2)
                self.assertEqual(f.lesson()['status'], 'needs_review')
                self.assertNotIn('read-only', f.lesson()['reason'])
                self.assertIsNone(f.lesson()['candidate_id'])
                self.assertEqual(before, after)
                self.assertFalse(f.calls)

    def test_no_second_attempt_when_the_source_or_ownership_changed(self):
        def collision(path):
            other = Path.home() / '.agents/skills/ledger-guide'
            other.mkdir(parents=True)
            (other / 'SKILL.md').write_text(path.read_text())

        for change, code in ((collision, 'ambiguous'), (lambda p: p.write_text(p.read_text() + 'Owner edit.'), 'version')):
            with self.subTest(code=code):
                f, calls, before, after = self.run_unbound(change=change)
                self.assertEqual(calls, [('reflector', False)])
                self.assertEqual(f.lesson()['task_target_issue'], code)
                self.assertEqual(f.lesson()['status'], 'needs_review')
                self.assertEqual(after, before + ('Owner edit.' if code == 'version' else ''))
                self.assertFalse(f.calls)

    def test_reconsideration_permission_read_only_limits_and_protected_text(self):
        fixture = json.dumps(['held', 'held-last'], indent=2)
        for options, issue in (({'reconsider': False}, 'policy'), ({'read_only': True}, 'filesystem'),
                               ({'extra': 'Write a report of account owners from the supplied ledger: held.'}, 'policy'),
                               ({'extra': f'```json\n{fixture}\n```'}, 'policy'),
                               ({'extra': 'a' * 160_001}, 'context')):
            with self.subTest(issue=issue):
                f, calls, before, after = self.run_unbound(**options)
                self.assertEqual(calls, [('reflector', False)])
                self.assertEqual(before, after)
                self.assertEqual(f.lesson()['task_target_issue'], issue)
                self.assertFalse(f.calls)

    def test_initial_comparison_rechecks_the_prepared_catalog_before_spending_an_attempt(self):
        description = 'Process ledger transfers for the weekly summary.'
        reached = []

        def before_send(f, name):
            reached.append(name)
            protect(f, description)

        f, calls, before, after = self.run_unbound(
            before_send=before_send, apply=False, early_limit=2, description=description)
        self.assertEqual(reached, ['reflector'])
        self.assertEqual(calls, [])
        self.assertEqual(learning_after_turn.status(f.db)['attempts_24h'], 0)
        self.assertEqual(before, after)
        self.assertFalse(learning.staged_candidates(f.config['state']))

    def check_late_protection(self, *, path=None, text=None):
        f = test_learning_task_review.TaskReviewTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        if path:
            before = f.prepare_native_resource(path)
        else:
            f.enable(existing=True)
            before = tree_hash(f.skill)
            # No native file proof or extended message that would independently
            # require reading the holdout fixture during task validation.
            f.native = False
            f.capture('west')
            f.capture('east')
        prepared, sent = [], []

        def send(prompt, output, model, **kwargs):
            payload = prompt[prompt.index('{"turns":'):]
            _, end = json.JSONDecoder().raw_decode(payload)
            if path:
                encoded = json.dumps(text)[1:-1]
                self.assertNotIn(encoded, payload[:end])
                self.assertIn(encoded, payload[end:])
                protect(f, text)
            else:
                self.assertIn(f.old, payload[:end])
                (f.project / 'evals/held.json').write_text(f.old)
            prepared.append(output.name)
            runtime.require_model_consent()
            sent.append(output.name)
            return {'status': 'failed'}

        with patch.object(runtime, 'run_model', side_effect=send):
            f.batch()
        self.assertEqual(prepared, ['reflector'])
        self.assertEqual(sent, [])
        self.assertEqual(tree_hash(f.skill), before)

    def test_initial_comparison_rechecks_an_appended_script(self):
        self.check_late_protection(path='scripts/owners.py', text='VALUE = "initial"')

    def test_initial_comparison_rechecks_an_appended_reference(self):
        self.check_late_protection(path='references/owners.md', text='Inspect transfers.')

    def test_initial_comparison_rechecks_holdout_files_for_short_tasks(self):
        self.check_late_protection()

    def check_refreshed_inputs(self, *, journal=False, unstable=False):
        from scripts import learning_tasks

        f = test_learning_task_review.TaskReviewTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.enable(existing=True)
        f.capture('west')
        f.capture('east')
        task, = learning_tasks.plan(f.db, f.config)
        f.db.commit()
        checks = []

        def current():
            checks.append(True)
            if unstable or len(checks) == 1:
                if journal:
                    with learning.connection(f.config) as writer:
                        case = dict(id='other', group='other', prompt='Summarize an unrelated forecast.', protect=True)
                        learning_observations.save_protected_cases(writer, f.skill.name, 'v1', [case])
                else:
                    # A new file identity with identical approved bytes is still eligible.
                    path = f.project / 'evals/held.json'
                    updated = path.with_suffix('.tmp')
                    updated.write_bytes(path.read_bytes())
                    updated.replace(path)
            return True

        with learning_task_target.comparison_inputs(f.config, f.db, task['rows'], {}, current=current):
            if unstable:
                with self.assertRaises(runtime.ModelLaunchDenied):
                    runtime.require_model_consent()
            else:
                runtime.require_model_consent()
        self.assertEqual(len(checks), 2)
        self.assertFalse(f.db.in_transaction)

    def test_comparison_tracks_protected_examples_in_the_shared_hermes_journal(self):
        import sqlite3

        f = test_learning_task_review.TaskReviewTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.enable(existing=True)
        profile = f.project.parent / 'hermes'
        state = learning.learning_state(f.project, profile)
        state.mkdir(mode=0o700, parents=True)
        config = {**f.config, 'task_profile': profile, 'state': state}
        db = sqlite3.connect(state / 'journal.sqlite')
        self.addCleanup(db.close)
        version = db.execute('PRAGMA data_version').fetchone()[0]
        # A second group can exclude a task even when the prompt and ID match.
        for group in ('first', 'second'):
            before = learning_task_target._input_version(config, db)
            case = dict(id='forecast', group=group, prompt='Summarize a fictional forecast.', protect=True)
            learning_observations.save_protected_cases(f.db, f.skill.name, 'v1', [case])
            f.db.commit()
            self.assertEqual(db.execute('PRAGMA data_version').fetchone()[0], version)
            self.assertNotEqual(before, learning_task_target._input_version(config, db), group)

    def test_comparison_rechecks_an_unrelated_journal_commit_without_losing_the_call(self):
        self.check_refreshed_inputs(journal=True)

    def test_comparison_rechecks_a_replaced_fixture_without_losing_the_call(self):
        self.check_refreshed_inputs()

    def test_comparison_defers_repeated_changes_without_looping(self):
        self.check_refreshed_inputs(unstable=True)

    def test_newly_protected_instruction_cannot_reach_the_second_request(self):
        instruction = 'Arrange the dated items into the approved monthly summary.'
        for stage in ('reflector', 'reflector-target', 'unrelated'):
            with self.subTest(stage=stage):
                changes = []

                def before_send(f, name):
                    if name == stage or (stage == 'unrelated' and name == 'reflector-target'):
                        protect(f, instruction if stage != 'unrelated' else 'Check a different report.')
                        changes.append(name)

                f, calls, before, after = self.run_unbound(
                    extra=instruction, before_send=before_send, apply=False, second='skip', early_limit=2)
                self.assertEqual(len(changes), 1)
                self.assertEqual(before, after)
                self.assertFalse(learning.staged_candidates(f.config['state']))
                self.assertEqual(learning_after_turn.status(f.db)['attempts_24h'], len(calls))
                if stage == 'unrelated':
                    self.assertEqual(calls, [('reflector', False), ('reflector-target', True)])
                else:
                    self.assertEqual(calls, [('reflector', False)])
                    self.assertEqual(f.lesson()['task_target_issue'], 'policy')

    def test_late_denial_cannot_undo_an_admitted_focus(self):
        def admitted(f, name):
            if name == 'reflector-target':
                denied = runtime.ModelLaunchDenied('Stopped after one admission')
                denied.previous_attempts = 1
                raise denied

        f, _, before, after = self.run_unbound(before_send=admitted, apply=False, early_limit=2)
        self.assertEqual(before, after)
        self.assertEqual(learning_after_turn.status(f.db)['attempts_24h'], 2)

    def test_sources_must_still_match_at_focused_dispatch(self):
        for changed in ('task', 'file'):
            with self.subTest(changed=changed):
                def before_send(f, name):
                    if name != 'reflector-target':
                        return
                    if changed == 'task':
                        f.db.execute("UPDATE observations SET excerpt='Superseded outcome'")
                    else:
                        path = f.skill / 'SKILL.md'
                        path.write_text(path.read_text() + 'Owner edit.')

                f, calls, before, after = self.run_unbound(before_send=before_send, apply=False, second='skip')
                self.assertEqual(calls, [('reflector', False)])
                self.assertEqual(after, before + ('Owner edit.' if changed == 'file' else ''))
                self.assertFalse(learning.staged_candidates(f.config['state']))

    def test_recheck_approval_and_never_adopt_changes_during_the_second_decision(self):
        def withdraw(path):
            policy = path.parents[3] / learning.CONFIG
            data = json.loads(policy.read_text())
            data['automation']['auto_apply'] = False
            write_json(policy, data)

        f, calls, before, after = self.run_unbound(change=withdraw)
        self.assertEqual(calls, [('reflector', False)])
        self.assertEqual(f.lesson()['task_target_issue'], 'policy')
        self.assertEqual(before, after)
        f, calls, before, after = self.run_unbound(second=lambda _, p: p.write_text(p.read_text() + 'Owner edit.'))
        self.assertEqual(len(calls), 2)
        self.assertEqual(f.lesson()['task_target_issue'], 'version')
        self.assertEqual(after, before + 'Owner edit.')
        self.assertFalse(f.calls)

    def test_early_comparison_reserves_its_own_attempt_in_the_rolling_window(self):
        for limit in (1, 2):
            with self.subTest(limit=limit):
                f, calls, before, after = self.run_unbound(early_limit=limit, second='skip')
                self.assertEqual(len(calls), limit)
                self.assertEqual(f.db.execute('SELECT count(*) FROM after_turn_attempts').fetchone()[0], limit)
                self.assertEqual(after, before)
                if limit == 1:
                    self.assertEqual(f.lesson()['task_target_issue'], 'budget')

    def test_long_context_is_bounded_and_manual_application_remains_manual(self):
        f, calls, before, after = self.run_unbound(extra='More guidance. ' * 4000, apply=False)
        self.assertEqual(calls, [('reflector', False), ('reflector-target', True)])
        self.assertEqual(before, after)
        self.assertNotIn('catalog', f.calls)
        self.assertTrue(f.lesson()['candidate_id'])

    def test_repeated_name_still_refers_to_one_unique_target(self):
        for name in ('', 'ledger-guide'):
            with self.subTest(name=name):
                fields = {'name': name, 'matches': ['ledger-guide', 'ledger-guide']}
                f, calls, before, after = self.run_unbound(first_fields=fields)
                self.assertEqual(calls, [('reflector', False), ('reflector-target', True)])
                self.assertEqual(f.lesson()['targets'], ['ledger-guide'])
                self.assertEqual(after, before.replace(f.old, f.old + ' ' + f.step))

    def test_exact_quote_in_first_draft_cannot_replace_failed_lookup(self):
        fields = {'name': 'ledger-guide', 'old_text': 'List each current holder.',
                  'new_text': 'List each current holder using the most recent transfer.'}
        f, calls, before, after = self.run_unbound(first_fields=fields, second='failed')
        self.assertEqual(calls, [('reflector', False), ('reflector-target', True)])
        self.assertIn(fields['old_text'], before)
        self.assertEqual(before, after)
        self.assertFalse(f.calls)
        self.assertFalse(learning.staged_candidates(f.config['state']))

    def test_skip_and_conflict_also_require_the_compared_file_version(self):
        for decision in ('skip', 'conflict'):
            def edit(reply, path):
                reply['decision'] = decision
                path.write_text(path.read_text() + 'Owner edit.')

            with self.subTest(decision=decision):
                f, calls, before, after = self.run_unbound(second=edit)
                self.assertEqual(len(calls), 2)
                self.assertEqual(f.lesson()['status'], 'needs_review')
                self.assertFalse(f.lesson().get('contradiction'))
                self.assertEqual(f.lesson()['task_target_issue'], 'version')
                self.assertEqual(after, before + 'Owner edit.')
                self.assertFalse(f.calls)

    def test_timeout_does_not_multiply_the_additional_request(self):
        config = {'continuous_v1': True, 'automation': {'reflect': True}}
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        material = {'turns': [], 'catalog': []}
        with (learning_retries.retry_policy(config, None, 1),
              patch('scripts.learning_worker.approved_runner'),
              patch('scripts.learning_retries.time.sleep'),
              patch('scripts.runtime._run_once', return_value={'status': 'timeout'}) as run):
            learning_task_target.focused_proposal(
                config, {**material, 'instruction_version': 'a' * 64}, {}, folder / 'single',
                'codex', {}, 'offline', timeout=1, skill_name='ledger-guide')
            self.assertEqual(run.call_count, 1)
            run.reset_mock()
            learning_task_target.focused_proposal(
                config, material, {}, folder / 'multiple', 'codex', {}, 'offline', timeout=1, skill_name=None)
            self.assertEqual(run.call_count, len(learning_retries.DELAYS) + 1)

    def test_no_extra_call_for_skip_conflict_or_complete_context(self):
        for decision in ('skip', 'conflict'):
            f, calls, before, after = self.run_unbound(first=decision)
            self.assertEqual(calls, [('reflector', False)])
            self.assertEqual(before, after)
        f, calls, before, after = self.run_unbound(description='Report ledger transfers.')
        self.assertEqual(calls, [('reflector', True)])
        self.assertEqual(after, before.replace(f.old, f.old + ' ' + f.step))


class TaskTargetTests(unittest.TestCase):
    def run_ambiguous(self, *, update_focused=None, first_decision='draft', fail_focused=False, withhold=False):
        fixture = test_learning_task_review.TaskReviewTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.decision = first_decision
        related = fixture.project.parent / '.agents/skills/search-ledger'
        related.mkdir(parents=True)
        (related / 'SKILL.md').write_text(
            '---\nname: search-ledger\ndescription: Search account ledgers.\n---\nFind matching rows.\n',
            encoding='utf-8',
        )
        fixture.enable(existing=True)
        before = tree_hash(fixture.skill)
        unrelated_before = tree_hash(related)
        fixture.capture('west')
        fixture.capture('east')
        phases = []
        lesson_ids = []

        def propose(prompt, output, model, **kwargs):
            phases.append(output.name)
            lesson_ids.append(kwargs.get('lesson_id'))
            if output.name == 'reflector-target':
                self.assertTrue(lesson_ids[0])
                self.assertEqual(lesson_ids[0], lesson_ids[1])
                payload, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns"'):])
                self.assertEqual(payload['eligible_targets'], ['report-owners'])
                self.assertIn('search-ledger', [entry['name'] for entry in payload['catalog']])
                self.assertLessEqual(kwargs['timeout'], 180)
                if fail_focused:
                    return {'status': 'failed'}
            run = fixture.propose(prompt, output, model, **kwargs)
            response = output / 'response.txt'
            result = json.loads(response.read_text(encoding='utf-8'))
            if output.name == 'reflector':
                result['matches'] = ['search-ledger', 'report-owners']
                if withhold:
                    self.assertIn(fixture.old, prompt)
                    protect(fixture, fixture.old)
            elif update_focused is not None:
                update_focused(result)
            write_json(response, result)
            return run

        with patch('scripts.runtime.run_model', side_effect=propose):
            fixture.batch()
        self.assertEqual(tree_hash(related), unrelated_before)
        return fixture, before, phases

    def test_newly_protected_text_stops_focused_owner_selection(self):
        f, before, phases = self.run_ambiguous(withhold=True)
        self.assertEqual(phases, ['reflector'])
        self.assertEqual(tree_hash(f.skill), before)
        self.assertFalse(learning.staged_candidates(f.config['state']))

    def test_selects_responsible_skill_and_runs_normal_independent_checks(self):
        fixture, before, phases = self.run_ambiguous()
        self.assertEqual(phases, ['reflector', 'reflector-target'])
        self.assertEqual(fixture.calls, ['reflect', 'reflect', 'review', 'catalog'])
        lesson = fixture.lesson()
        self.assertEqual(lesson['targets'], ['report-owners'])
        self.assertEqual(len(lesson['task_results']), 2)
        published, = learning.staged_candidates(fixture.config['state'])
        self.assertEqual(published['status'], 'applied_checked')
        self.assertNotEqual(tree_hash(fixture.skill), before)

    def test_wrong_skill_and_unmatched_anchor_keep_the_original_review(self):
        for update in (lambda result: result.update(matches=['search-ledger']),
                       lambda result: result.update(name='report-owners'),
                       lambda result: result.update(old_text='Text from a different skill.')):
            with self.subTest(update=update):
                fixture, before, phases = self.run_ambiguous(update_focused=update)
                lesson = fixture.lesson()
                self.assertEqual(phases, ['reflector', 'reflector-target'])
                self.assertEqual(lesson['status'], 'needs_review')
                self.assertEqual(lesson['targets'], ['report-owners', 'search-ledger'])
                self.assertEqual(len(lesson['task_results']), 2)
                self.assertIsNone(lesson['candidate_id'])
                self.assertEqual(tree_hash(fixture.skill), before)

    def test_failed_focus_preserves_checked_inputs(self):
        fixture, before, phases = self.run_ambiguous(fail_focused=True)
        self.assertEqual(phases, ['reflector', 'reflector-target'])
        self.assertEqual(len(fixture.lesson()['task_results']), 2)
        self.assertEqual(fixture.lesson()['status'], 'needs_review')
        self.assertEqual(tree_hash(fixture.skill), before)

    def test_target_selection_does_not_reuse_an_unfinished_response(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / 'reflector-target'

        def interrupted(prompt, output, model, **kwargs):
            write_json(output / 'request.json', {'prompt': prompt, 'harness': 'codex'})
            write_json(output / 'response.txt', {'decision': 'skip'})
            write_json(output / 'run.json', {'status': 'completed'})
            raise KeyboardInterrupt

        def select():
            return learning_task_target.focused_proposal(
                {}, {'turns': [], 'catalog': []}, {}, folder, 'codex', {}, 'offline', timeout=1, skill_name=None)

        with (patch('scripts.learning_worker.approved_runner'),
              patch('scripts.runtime.run_model', side_effect=interrupted) as model):
            with self.assertRaises(KeyboardInterrupt):
                select()
            self.assertIsNone(select())
            model.assert_called_once()

    def test_prompt_limits_stop_model_invocation(self):
        with patch.object(learning_task_target, 'MAX_PROMPT_BYTES', 1):
            fixture, before, phases = self.run_ambiguous()
        self.assertEqual(phases, [])
        self.assertIn('input limit', fixture.lesson()['reason'])
        self.assertEqual(tree_hash(fixture.skill), before)

        focused_proposal = learning_task_target.focused_proposal

        def capped_focused(*args, **kwargs):
            with patch.object(learning_task_target, 'MAX_PROMPT_BYTES', 1):
                return focused_proposal(*args, **kwargs)

        with patch.object(learning_task_target, 'focused_proposal', side_effect=capped_focused):
            fixture, before, phases = self.run_ambiguous()
        self.assertEqual(phases, ['reflector'])
        self.assertEqual(fixture.lesson()['status'], 'needs_review')
        self.assertEqual(len(fixture.lesson()['task_results']), 2)
        self.assertEqual(tree_hash(fixture.skill), before)

    def test_conflict_and_skip_in_either_phase_do_not_publish(self):
        for decision, status in (('conflict', 'needs_review'), ('skip', 'nothing_to_save')):
            for first in (True, False):
                with self.subTest(decision=decision, first=first):
                    fixture, before, phases = self.run_ambiguous(
                        first_decision=decision if first else 'draft',
                        update_focused=lambda result: result.update(decision=decision, matches=[]),
                    )
                    self.assertEqual(phases, ['reflector'] if first else ['reflector', 'reflector-target'])
                    self.assertEqual(fixture.lesson()['status'], status)
                    self.assertEqual(fixture.lesson().get('contradiction', False), decision == 'conflict')
                    self.assertEqual(tree_hash(fixture.skill), before)

    def test_home_destination_requires_eligibility_and_no_project_patch(self):
        catalog = {'home-report': {'skills': [{'description': 'Report account owners.', 'excerpt': ''}],
                                   'ambiguous': False}}
        proposal = {'matches': ['home-report'], 'old_text': '', 'new_text': '', 'name': '', 'skill_md': ''}
        self.assertEqual(learning_task_target.instruction_destinations({}, catalog, {}, {}, {}), {})
        destinations = learning_task_target.instruction_destinations({}, catalog, {}, {'home-report': {}}, {})
        self.assertTrue(learning_task_target.has_targeted_edit(proposal, destinations))
        self.assertFalse(learning_task_target.has_targeted_edit({**proposal, 'new_text': 'Change.'}, destinations))
