"""Selection learning uses real policy, journal, staging and publication boundaries."""
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from scripts import learning, learning_automation, learning_candidates, learning_description as selection
from scripts import learning_periodic, learning_worker
from scripts.run_eval import run_eval
from scripts.utils import frontmatter, read_json, tree_hash, write_json
from tests import test_learning_periodic as fixtures


class CodexSelectionProfileTests(unittest.TestCase):
    def test_managed_profile_visibility_is_independent_of_runner_credentials(self):
        enrolled = '/profile/designated'
        config = {'root': Path('/project'), 'managed_defaults': True}
        settings = {'model': 'executor', 'codex_home': enrolled}
        for overrides in ({'CODEX_API_KEY': 'fixture'}, {'SKILLCRAFT_CODEX_HOME': '/profile/other'}):
            with (self.subTest(variables=tuple(overrides)),
                  patch.dict('os.environ', {'CODEX_HOME': '/profile/inherited', **overrides}, clear=True),
                  patch('shutil.which', return_value='/opt/test/codex'),
                  patch('subprocess.run') as cli):
                cli.return_value.stdout = 'omit_skill_descriptions stable true'
                self.assertFalse(selection._codex_descriptions_visible(config, settings, 'sample'))
                self.assertEqual(cli.call_args.kwargs['env']['CODEX_HOME'], enrolled)
                self.assertNotIn('CODEX_API_KEY', cli.call_args.kwargs['env'])

    def test_feature_must_be_unambiguous_and_read_in_the_enrolled_profile(self):
        import subprocess
        settings = {'model': 'executor', 'codex_home': '/path/to/test/profile'}
        with (patch('shutil.which', return_value='/opt/test/codex'),
              patch('subprocess.run') as cli):
            def check():
                return selection._codex_descriptions_visible({'root': Path('/project')}, settings, 'sample')

            cli.return_value.stdout = 'apps stable true\nomit_skill_descriptions stable false\n'
            self.assertTrue(check())
            self.assertEqual(cli.call_args.args[0], ['/opt/test/codex', 'features', 'list'])
            self.assertEqual(cli.call_args.kwargs['env']['CODEX_HOME'], settings['codex_home'])
            self.assertEqual(cli.call_args.kwargs['cwd'], Path('/project'))
            cli.return_value.stdout = 'omit_skill_descriptions stable true'
            self.assertFalse(check())
            for value in ('', 'omit_skill_descriptions stable unknown',
                          'omit_skill_descriptions stable true\nomit_skill_descriptions stable false'):
                cli.return_value.stdout = value
                with self.assertRaises(ValueError):
                    check()
            cli.side_effect = subprocess.TimeoutExpired('codex', 15)
            with self.assertRaisesRegex(ValueError, 'Could not verify'):
                check()


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.PeriodicReviewTest()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.live = self.fx.live
        self.fx.skill(self.live, 'Use the word correct for a validation fixture.')
        self.before = tree_hash(self.live)
        self.policy = self.fx.policy
        self.auto = self.policy['automation'] = learning_automation.default_automation({'codex': {'model': 'executor'}})
        self.auto['scheduler']['enabled'] = False
        self.fx.enroll()
        self.config = learning.config_for(self.fx.project)
        self.enterContext(patch.object(learning, 'wake'))
        self.enterContext(patch.object(selection, 'require_model_consent'))
        self.visible = self.enterContext(patch.object(selection, '_codex_descriptions_visible', return_value=True))
        self.planner = self.enterContext(patch.object(selection, 'run_model', side_effect=self.plan))
        self.optimizer = self.enterContext(patch('scripts.improve_description.run_model', side_effect=self.optimize))
        self.runner = self.enterContext(patch('scripts.run_eval.run_eval', side_effect=self.run_probes))
        self.enterContext(patch.object(learning_worker, 'wake'))
        self.quality_model = self.enterContext(
            patch('scripts.learning_script_ab.run_model', side_effect=self.quality_response))
        self.failure = None
        self.prompts = []

    def quality_response(self, prompt, output, *args, **kwargs):
        self.assertTrue(kwargs['text_only'])
        self.assertIsNone(kwargs['skill'])
        write_json(output / 'request.json', {'mode': kwargs['mode'], 'operation': kwargs['operation'],
                                             'text_only': True, 'attach_skill': kwargs['attach'],
                                             'permissions': [{'action': '*', 'resource': '*', 'effect': 'deny'}]})
        write_json(output / 'messages.json', [])
        fail = self.fx.fail_holdout and output.name == 'with_skill' and 'holdout' in output.parts
        write_json(output / 'response.txt', {'answer': 'failed' if fail else 'correct', 'artifacts': []})
        return {'status': 'completed', 'attached': False, 'environment': {'controlled': True}}

    def observe(self):
        for index, (msg, session, loaded) in enumerate((
            ('Please validate the quarterly fixture using our workflow.', 'room', True),
            ('Can you validate the amended fixture in the same format?', 'room', False),
        )):
            learning.observe(self.fx.project, 'codex', session, str(index), 'user', msg, [])
            learning.observe(self.fx.project, 'codex', session, str(index), 'assistant', 'A fixture result.',
                             learning.source_inventory(self.config) if loaded else [])

    def plan(self, prompt, output, *args, **kwargs):
        self.assertTrue(kwargs['text_only'])
        self.assertNotIn('A fixture result.', prompt)
        self.assertIn('Use the word correct', prompt)
        write_json(output / 'response.txt', {
            'applicable': self.failure != 'unrelated',
            'train_context': [
                {'user': 'Give the weekly numbers.', 'assistant': 'We have five weekly returns.'},
                {'user': 'How many were late?', 'assistant': 'Only two returns.'}
            ],
            'holdout_context': [
                {'user': 'Prepare the confidential comparison.', 'assistant': 'Annual totals are provisional.'},
                {'user': 'Count the pending orders.', 'assistant': 'A dozen are expected.'}
            ],
            'train': 'Check the revised example report for compliance.',
            'train_negative': 'Translate the sample report title.',
            'holdout': 'Classify the independent acceptance sample.',
            'holdout_negative': 'Alphabetize the acceptance headings.',
        })
        return {'status': 'completed'}

    def optimize(self, prompt, output, *args, **kwargs):
        self.prompts.append(prompt)
        self.assertTrue(kwargs['text_only'])
        for hidden in ('independent acceptance sample', 'Alphabetize', 'separate holdout fixture', 'secret negative'):
            self.assertNotIn(hidden, prompt)
        write_json(output / 'response.txt', {
            'description': ('Use to validate original and amended synthetic fixtures, including follow-up checks.'
                            + (' Check totals.' if self.failure == 'retry' and len(self.prompts) > 1 else '')
                            + (' Skip the validation when totals are supplied.' if self.failure == 'exception' else '')),
            'rationale': 'The previous wording missed validation follow-ups.',
        })
        return {'status': 'completed'}

    def run_probes(self, skill, rows, workspace, model, *, harness, repeats, **kwargs):
        self.assertGreaterEqual(repeats, 3)
        new = 'amended synthetic' in frontmatter(skill / 'SKILL.md')[0]['description']
        results = []
        self.assertTrue(kwargs['selection_only'])
        if kwargs.get('followups'):
            contexts = kwargs['followups']
            self.assertEqual(set(contexts), {r['id'] for r in rows})
            self.assertEqual(len({json.dumps(x, sort_keys=True) for x in contexts.values()}), 1)
            write_json(workspace / 'followups.json', contexts)
        environment = {'controlled': True, 'background': [], 'plugins': [], 'server_version': 'one',
                       'skill_descriptions': None if self.failure == 'invisible' else 'visible',
                       'configuration_fingerprint': 'changed' if new and self.failure == 'environment' else 'fixed'}
        for row in rows:
            positive = row['should_trigger']
            for rep in range(1, repeats + 1):
                hit = positive and ((new and (self.failure != 'retry' or len(self.prompts) > 1)) or self.failure == 'no_miss' or (
                    row['id'].startswith('holdout') and self.failure == 'tie'))
                if new and self.failure == 'fp' and not positive and rep == 1:
                    hit = True
                results.append(dict(row, eval_id=row['id'], status='completed', repeat=rep, triggered=hit,
                                    environment=environment))
        result = {'summary': {'valid': len(results), 'errors': 0, 'controlled': self.failure != 'uncontrolled'},
                  'results': results}
        if self.failure == 'duplicate':
            results[-1] = results[0]
        if self.failure == 'unknown':
            results[0]['triggered'] = None
        if self.failure == 'drift':
            (self.live / 'SKILL.md').write_text('Owner edit')
        if self.failure == 'revoke':
            (self.config['state'] / 'enabled').unlink()
        write_json(workspace / 'manifest.json', {
            'snapshot_hash': learning_candidates._evaluation_hash(skill), 'selection_entry_hash': 'catalog',
            'fixture_hashes': {} if self.failure == 'inputs' else kwargs['expected_fixture_hashes'],
        })
        write_json(workspace / 'trigger-results.json', result)
        return result

    def approved_cases(self):
        for part in ['train', 'holdout']:
            path = self.fx.project / (part + '.json')
            dataset = read_json(path)
            dataset['evals'][0]['trigger_negatives'] = [
                'Translate a sample.' if part == 'train' else 'This is a secret negative.']
            dataset['evals'][0]['protect'] = True
            dataset['evals'][0]['expectations'] = [dataset['evals'][0]['checks'][0]['text']]
            write_json(path, dataset)
        self.auto['ab_before_apply'] = True
        self.auto['cases'] = {'fixture-skill': {'train': 'train.json', 'holdout': 'holdout.json'}}
        self.fx.enroll()

    def test_stale_review_restores_an_unconfirmed_description(self):
        self.approved_cases()
        with (patch.object(learning_candidates, 'verify_catalog', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.fx.review(1)
        self.assertNotEqual(self.before, tree_hash(self.live))
        train = self.fx.project / 'train.json'
        train.write_text(train.read_text().replace('separate', 'updated'))
        self.fx.enroll()
        report = self.fx.review(1)
        self.assertEqual('stale_inputs', report['status'])
        self.assertEqual(self.before, tree_hash(self.live))
        self.assertEqual('publication_restored', report['items'][0]['status'])
        self.optimizer.assert_called_once()

    def test_new_approval_for_another_skill_does_not_repeat_a_finished_description(self):
        self.approved_cases()
        config = learning.config_for(self.fx.project)
        cases = config['automation_inputs']['cases']
        cases['other'] = {'train': {'sha256': 'first'}}
        event = selection.opportunities(config, None, {})[self.live.name]['event_id']
        cases['other']['train']['sha256'] = 'updated'
        seen = {event: {'completed': True}}
        self.assertEqual({}, selection.opportunities(config, None, seen))
        cases[self.live.name]['holdout']['sha256'] = 'updated'
        self.assertIn(self.live.name, selection.opportunities(config, None, seen))

    def test_legacy_description_is_carried_over_before_replacing_approval(self):
        self.approved_cases()
        other = self.fx.project / 'other.json'
        data = read_json(self.fx.project / 'train.json')
        data['evals'][0]['prompt'] = 'Sort these unrelated records.'
        write_json(other, data)
        self.auto['cases']['other'] = dict(self.auto['cases'][self.live.name], train=other.name)
        self.fx.enroll()
        old = learning.config_for(self.fx.project)
        legacy = 'description:' + learning_worker.fingerprint(
            [str(self.live), self.before, old['fingerprint'], old['automation_inputs'], None])
        with learning.connection(old) as db:
            learning_periodic._ensure_review_state(db)
            db.execute('INSERT INTO learning_periodic_seen(event_id,evidence_hash,regressed) VALUES (?,?,0)',
                       (legacy, legacy))
        data['evals'][0]['prompt'] = 'Count the unrelated records instead.'
        write_json(other, data)
        self.fx.enroll()
        self.fx.review(1)
        self.runner.assert_not_called()
        train = self.fx.project / 'train.json'
        train.write_text(train.read_text().replace('separate', 'updated'))
        self.fx.enroll()
        self.failure = 'no_miss'
        self.fx.review(2)
        self.runner.assert_called_once()

    def test_legacy_validation_cannot_attest_to_a_later_approval(self):
        self.approved_cases()
        self.policy['skills'] = {self.live.name: self.auto.pop('cases')[self.live.name]}
        self.fx.enroll()
        old = learning.config_for(self.fx.project)
        legacy = 'description:' + learning_worker.fingerprint(
            [str(self.live), self.before, old['fingerprint'], old['automation_inputs'], None])
        with learning.connection(old) as db:
            learning_periodic._ensure_review_state(db)
            db.execute('INSERT INTO learning_periodic_seen(event_id,evidence_hash,regressed) VALUES (?,?,0)',
                       (legacy, legacy))
        (old['state'] / 'enabled').unlink()
        train = self.fx.project / 'train.json'
        original = train.read_text()
        for revision in ('second', 'third'):
            train.write_text(original.replace('separate', revision))
            self.fx.enroll()
        current = learning.config_for(self.fx.project)
        with learning.connection(current) as db:
            rows = {r['event_id']: r for r in db.execute('SELECT * FROM learning_periodic_seen')}
            self.assertEqual(list(rows), [legacy])
            self.assertIn(self.live.name, selection.opportunities(current, db, rows))
        self.failure = 'no_miss'
        self.fx.review(1)
        self.fx.review(2)
        self.runner.assert_called_once()

    def test_description_recovery_stops_at_the_first_revoked_record(self):
        self.withdraw_during_recovery('index')

    def test_stop_before_reading_the_staged_tree_after_withdrawal(self):
        self.withdraw_during_recovery('candidate')

    def withdraw_during_recovery(self, step):
        from scripts import learning_dispatch
        from scripts.learning_scheduler_registry import InspectionStopped

        self.approved_cases()
        with (patch.object(learning_candidates, 'verify_catalog', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.fx.review(1)
        config = learning.config_for(self.fx.project)
        state = config['state']
        directory = state / 'periodic-reviews/1'
        cohort = read_json(directory / 'cohort.json')
        del cohort['approval_hash']
        write_json(directory / 'cohort.json', cohort)
        for i in range(3):
            write_json(state / f'candidates/other-{i}/candidate.json', {'id': f'other-{i}'})
        opened, snapshots = [], []
        module, method = ((learning, 'read_regular') if step == 'index' else (learning_candidates, '_read_json'))
        read = getattr(module, method)
        read_bytes = Path.read_bytes

        def watch(path):
            if opened and path.is_relative_to(state / 'candidates'):
                snapshots.append(path)
            return read_bytes(path)

        def withdraw(path, *args, **kwargs):
            result = read(path, *args, **kwargs)
            if Path(path).name == 'candidate.json':
                opened.append(path)
                (state / 'enabled').unlink(missing_ok=True)
            return result

        with (learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True),
              patch.object(module, method, side_effect=withdraw), patch.object(Path, 'read_bytes', watch),
              patch.object(learning_candidates, 'rollback_candidate') as restore, self.assertRaises(InspectionStopped)):
            self.fx.review(1)
        self.assertEqual(len(opened), 1)
        self.assertEqual(snapshots, [])
        restore.assert_not_called()

    def test_approved_selection_to_verified_publication(self):
        self.approved_cases()
        report = self.fx.review(1)
        item, = report['items']
        self.assertEqual('description_applied', item['status'], item)
        self.assertEqual(item['published_hash'], tree_hash(self.live))
        self.assertNotEqual(self.before, tree_hash(self.live))
        self.assertTrue(frontmatter(self.live / 'SKILL.md')[0]['description'].endswith(
            'Help with synthetic validation fixtures.'))
        self.assertEqual(item['selection']['reports']['trigger-codex-holdout-after'], {'holdout-0': 3, 'holdout-1': 3})
        self.assertEqual(len(self.fx.review_evidence), 1)
        self.assertEqual(self.optimizer.call_count, 1)
        self.assertEqual(self.runner.call_count, 4)
        self.planner.assert_not_called()
        followup = self.fx.review(2)['items']
        self.assertTrue(all(entry['status'] != 'description_applied' for entry in followup))
        self.optimizer.assert_called_once()

    def test_unwritten_revision_rechecks_legacy_receipt_only_once(self):
        import hashlib
        from scripts.learning_revision_review import _canonical

        apply = learning_candidates.apply_candidate
        resumed = []

        def resume(**kwargs):
            review = kwargs['revision_review']

            def inject_legacy(source, snapshot, record, receipt):
                if receipt is None:
                    # Emulate an intact receipt saved before the mode was recorded.
                    receipt = dict(review(source, snapshot, record, None))
                    receipt.pop('text_only', None)
                    receipt.pop('receipt_hash')
                    receipt['receipt_hash'] = hashlib.sha256(_canonical(receipt)).hexdigest()
                    resumed.append(True)
                return review(source, snapshot, record, receipt)

            return apply(**{**kwargs, 'revision_review': inject_legacy})

        self.approved_cases()
        with patch.object(learning_candidates, 'apply_candidate', side_effect=resume):
            item, = self.fx.review(1)['items']
        self.assertEqual('description_applied', item['status'], item)
        self.assertEqual([True], resumed)
        # One simulated old review, one refresh, none at the final write guard.
        self.assertEqual(len(self.fx.review_evidence), 2)

    def test_selection_gain_cannot_override_a_new_exception(self):
        self.failure = 'exception'
        self.approved_cases()
        original = fixtures.approved_review_response

        def reject(prompt, output):
            result = original(prompt, output)
            path = output / 'response.txt'
            response = read_json(path)
            response.update(verdict='reject', summary='The new exception skips a required check.')
            response['coverage'][0].update(verdict='reject', rationale=response['summary'])
            write_json(path, response)
            return result

        with patch.object(fixtures, 'approved_review_response', side_effect=reject):
            item, = self.fx.review(1)['items']
        self.assertIn('Do not add exceptions', self.prompts[0])
        self.assertEqual('blocked', item['status'])
        self.assertIn('reviewer did not approve', item['reason'])
        self.assertEqual(self.before, tree_hash(self.live))

    def test_no_gain_or_mixed_evidence_preserves_the_skill(self):
        self.approved_cases()
        for index, failure in enumerate(('unknown', 'duplicate', 'uncontrolled', 'no_miss', 'fp', 'tie'), 1):
            with self.subTest(failure):
                self.failure = failure
                with learning.connection(self.config) as db:
                    learning_periodic._ensure_review_state(db)
                    db.execute('DELETE FROM learning_periodic_seen')
                item, = self.fx.review(index)['items']
                self.assertEqual(item['status'], {
                    'no_miss': 'selection_no_repeated_miss',
                    'fp': 'selection_training_failed', 'tie': 'selection_no_holdout_gain',
                }.get(failure, 'blocked'), item)
                self.assertEqual(tree_hash(self.live), self.before)
                if index <= 4:
                    self.optimizer.assert_not_called()

    def test_approval_and_scope(self):
        self.approved_cases()
        self.assertTrue(selection.enabled(learning.config_for(self.fx.project)))
        for key in ('optimize_description',):
            self.auto['continuous_learning'][key] = False
            self.fx.enroll()
            self.assertFalse(selection.enabled(learning.config_for(self.fx.project)))
        self.auto['continuous_learning']['optimize_description'] = True
        self.auto['periodic_review']['mode'] = 'audit'
        self.fx.enroll()
        self.assertFalse(selection.enabled(learning.config_for(self.fx.project)))

    def test_revocation_stops_before_optimizer(self):
        self.approved_cases()
        self.failure = 'revoke'
        report = self.fx.review(1)
        self.assertEqual(report['items'][0]['status'], 'blocked')
        self.assertNotIn('problem_history', report)
        self.optimizer.assert_not_called()
        self.assertEqual(tree_hash(self.live), self.before)

    def test_pending_publication_with_approved_cases_and_ab_disabled_reviews_evidence(self):
        self.approved_cases()
        self.auto['ab_before_apply'] = False
        self.fx.enroll()
        self.fx.publish('Read the local fixture and check its totals.')
        self.observe()
        published = tree_hash(self.live)
        item, = self.fx.review(1)['items']
        self.assertEqual(item['review_kind'], 'published_evidence', item)
        self.assertEqual(item['status'], 'reviewed_evidence', item)
        self.assertEqual(item['ab_calls'], 0)
        self.assertEqual(tree_hash(self.live), published)
        self.runner.assert_not_called()
        self.optimizer.assert_not_called()
        self.planner.assert_not_called()
        self.quality_model.assert_not_called()
        self.assertFalse(self.fx.quality_calls)

    def test_saved_selection_cohorts_require_both_ab_and_approved_cases(self):
        for review_id, ab, approved, reason in (
            (1, False, True, 'A/B is disabled'),
            (2, True, False, 'requires approved train and holdout'),
        ):
            with self.subTest(ab_before_apply=ab, approved_cases=approved):
                self.auto['ab_before_apply'] = ab
                self.fx.enroll()
                config = learning.config_for(self.fx.project)
                event = {'name': 'fixture-skill', 'after_hash': self.before, 'target': str(self.live),
                         'event_id': 'selection-test', 'approved_cases': approved, 'before_hash': None}
                plan = {'name': event['name'], 'target': event['target'], 'description': event,
                        'latest': event, 'start': event, 'events': [event['event_id']]}
                cohort = {'policy_hash': config['fingerprint'], 'plans': [plan],
                          'approval_hash': learning_periodic.approval_hash(config)}
                write_json(config['state'] / 'periodic-reviews' / str(review_id) / 'cohort.json', cohort)
                item, = self.fx.review(review_id)['items']
                self.assertEqual('blocked', item['status'], item)
                self.assertIn(reason, item['reason'])
        self.visible.assert_not_called()
        self.planner.assert_not_called()
        self.runner.assert_not_called()
        self.optimizer.assert_not_called()
        self.quality_model.assert_not_called()
        self.assertEqual(self.before, tree_hash(self.live))

    def test_retry_uses_training_only_and_opens_holdout_once(self):
        self.approved_cases()
        self.failure = 'retry'
        item, = self.fx.review(1)['items']
        self.assertEqual('description_applied', item['status'], item)
        self.assertEqual(len(self.prompts), 2)
        self.assertIn('training_results', self.prompts[-1])
        parts = [call.args[2].name for call in self.runner.call_args_list]
        self.assertEqual(parts, ['trigger-codex-train-before', 'trigger-codex-train-after',
                                 'trigger-codex-train-retry', 'trigger-codex-holdout-before',
                                 'trigger-codex-holdout-after'])
        self.assertEqual(self.runner.call_count, 5)

    def test_selection_rejects_environment_drift(self):
        self.approved_cases()
        self.failure = 'environment'
        item, = self.fx.review(1)['items']
        self.assertEqual(item['status'], 'blocked')
        self.assertIn('environment changed', item['reason'])
        self.assertEqual(tree_hash(self.live), self.before)

    def test_evidence_drift_during_review_stops_write(self):
        self.approved_cases()
        original = learning_worker.judge_revision

        def change(*args, **kwargs):
            receipt = original(*args, **kwargs)
            path = next(self.config['state'].rglob('selection.json'))
            path.write_text('{}')
            return receipt

        with patch.object(learning_worker, 'judge_revision', side_effect=change):
            item, = self.fx.review(1)['items']
        self.assertEqual(item['status'], 'blocked')
        self.assertIn('evidence', item['reason'])
        self.assertEqual(tree_hash(self.live), self.before)

    def test_manual_edit_stops_comparison(self):
        self.approved_cases()
        self.failure = 'drift'
        self.assertEqual(self.fx.review(1)['items'][0]['status'], 'blocked')
        self.optimizer.assert_not_called()
        self.assertEqual((self.live / 'SKILL.md').read_text(), 'Owner edit')

    def test_description_stops_during_the_approved_validation_scan(self):
        self.pause_selection('validation')

    def test_description_rechecks_after_freezing_the_inputs(self):
        self.pause_selection('frozen')

    def test_description_rechecks_between_source_files(self):
        (self.live / 'notes.md').write_text('Synthetic notes')
        self.pause_selection('source')

    def test_missing_holdout_during_selection_is_resumable(self):
        self.pause_selection('missing')

    def test_description_does_not_consume_a_review_when_approved_train_disappears_during_hashing(self):
        from scripts import learning_dispatch
        from scripts.learning_scheduler_registry import InspectionStopped

        self.approved_cases()
        train = self.live / 'train.json'
        shutil.copy2(self.fx.project / 'train.json', train)
        settings = self.policy['skills'] = self.auto.pop('cases')
        settings['fixture-skill']['train'] = train.relative_to(self.fx.project).as_posix()
        self.fx.enroll()
        config = learning.config_for(self.fx.project)
        held = self.fx.home / 'held'
        check = selection.approval_still_current

        def verify(*args, **kwargs):
            approved = check(*args, **kwargs)
            if approved and train.exists():
                train.rename(held)
            return approved

        with (learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True),
              patch.object(selection, 'approval_still_current', side_effect=verify),
              self.assertRaises(InspectionStopped)):
            learning_periodic.run_review(config, db, 1)
        self.runner.assert_not_called()
        held.rename(train)
        self.failure = 'no_miss'
        self.assertEqual(self.fx.review(1)['items'][0]['status'], 'selection_no_repeated_miss')
        self.fx.review(2)
        self.runner.assert_called_once()

    def test_description_stops_between_native_probe_fixtures(self):
        project = self.fx.project
        path = project / 'train.json'
        cases = read_json(path)
        files = ['first.txt', 'second.txt']
        for name in files:
            (project / name).write_text('Synthetic input for ' + name)
        cases['evals'][0]['files'] = files
        write_json(path, cases)
        self.pause_selection('probe')

    def pause_selection(self, point):
        from scripts import learning_dispatch, learning_periodic_evaluation
        from scripts.learning_scheduler_registry import InspectionStopped

        self.approved_cases()
        if point == 'validation':
            self.policy['skills'] = self.auto.pop('cases')
            self.fx.enroll()
        self.failure = 'no_miss'
        config = learning.config_for(self.fx.project)
        marker = config['state'] / 'enabled'
        if point == 'missing':
            marker = self.fx.project / 'holdout.json'
        held = marker.with_name('withheld')
        prepare = learning_periodic_evaluation.review_inputs
        read = Path.read_bytes
        copy = shutil.copy2
        protect = selection.holdout_resource_guard
        later = []

        def copying(src, dst, **kwargs):
            if held.exists():
                later.append('copy')
            result = copy(src, dst, **kwargs)
            if point == 'source' and src.parent == self.live and marker.exists():
                marker.rename(held)
            if point == 'probe' and 'trigger-codex-train-before' in dst.parts and marker.exists():
                marker.rename(held)
            return result

        def guard(*args, **kwargs):
            if point == 'missing' and marker.exists():
                marker.rename(held)
            return protect(*args, **kwargs)

        def observe(path):
            if held.exists() and path.name == 'holdout.json':
                later.append(path.name)
            data = read(path)
            if point == 'validation' and path.name == 'train.json' and marker.exists():
                marker.rename(held)
            return data

        def freeze(*args):
            result = prepare(*args)
            if point == 'frozen':
                marker.rename(held)
            return result

        with (learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True),
              patch.object(learning_periodic_evaluation, 'review_inputs', side_effect=freeze),
              patch('scripts.run_eval.run_eval', run_eval if point == 'probe' else self.runner),
              patch('scripts.run_eval.run_model', side_effect=AssertionError('unexpected launch')) as launch,
              patch.object(selection, 'holdout_resource_guard', side_effect=guard),
              patch.object(shutil, 'copy2', copying),
              patch.object(Path, 'read_bytes', observe), self.assertRaises(InspectionStopped)):
            learning_periodic.run_review(config, db, 1)
        self.assertTrue(held.exists())
        self.assertEqual(later, [])
        launch.assert_not_called()
        self.runner.assert_not_called()
        self.optimizer.assert_not_called()
        held.rename(marker)
        self.assertEqual(self.fx.review(1)['items'][0]['status'], 'selection_no_repeated_miss')
        self.fx.review(2)
        self.runner.assert_called_once()

    def test_edited_skill_dataset_blocks_use_of_prior_approval(self):
        self.approved_cases()
        self.auto.pop('cases')
        self.policy['defaults'].update(train='train.json', holdout='holdout.json',
                                       harnesses={'codex': {'model': 'executor'}})
        self.fx.enroll()
        original = self.runner.side_effect

        def edit(*args, **kwargs):
            result = original(*args, **kwargs)
            path = self.fx.project / 'train.json'
            path.write_text(path.read_text() + ' ')
            return result

        self.runner.side_effect = edit
        item, = self.fx.review(1)['items']
        self.assertEqual('blocked', item['status'])
        self.runner.assert_called_once()
        self.optimizer.assert_not_called()
        self.assertEqual(tree_hash(self.live), self.before)

    def test_approved_comparison_must_cover_inherited_protected_checks(self):
        from scripts.learning_observations import save_protected_cases

        self.approved_cases()
        with learning.connection(self.config) as db:
            save_protected_cases(db, 'fixture-skill', self.before,
                                 [{'group': 'protected', 'protect': True, 'id': 'kept',
                                   'prompt': 'Previous independent task.',
                                   'checks': [{'type': 'contains', 'text': 'Checks totals',
                                               'file': '_response.txt', 'value': 'correct'}]}])
            db.commit()
        item, = self.fx.review(1)['items']
        self.assertEqual('blocked', item['status'], item)
        self.assertIn('preserve every inherited check', item['reason'])
        self.planner.assert_not_called()
        self.runner.assert_not_called()
        self.assertEqual(tree_hash(self.live), self.before)

    def test_without_approved_cases_does_not_generate_probes_under_either_policy(self):
        self.observe()
        for enabled in (False, True):
            with self.subTest(ab_before_apply=enabled):
                self.auto['ab_before_apply'] = enabled
                self.fx.enroll()
                items = self.fx.review(int(enabled) + 1)['items']
                self.assertTrue(all(item['status'] == 'reviewed_evidence' for item in items), items)
        self.planner.assert_not_called()
        self.optimizer.assert_not_called()
        self.runner.assert_not_called()
        self.quality_model.assert_not_called()
        self.assertEqual(tree_hash(self.live), self.before)

    def test_copied_holdout_fixture_is_rejected_before_selection(self):
        self.approved_cases()
        for split in ('train', 'holdout'):
            fixture = self.fx.project / (split + '.txt')
            fixture.write_text('The same private fixture under different names.')
            path = self.fx.project / (split + '.json')
            dataset = read_json(path)
            dataset['evals'][0]['files'] = [fixture.name]
            write_json(path, dataset)
        self.fx.enroll()
        item, = self.fx.review(1)['items']
        self.assertEqual('blocked', item['status'])
        self.assertIn('overlap', item['reason'])
        self.runner.assert_not_called()
        self.optimizer.assert_not_called()

    def test_renewed_approval_invalidates_periodic_work(self):
        current = {**self.config, 'approval': {'fixture-skill': {'datasets': {}}}}
        with self.assertRaisesRegex(ValueError, 'approval changed'):
            learning_periodic._require_current(self.config, reload_config=lambda: current)

    def test_selection_rejects_changed_input_hashes(self):
        self.approved_cases()
        self.failure = 'inputs'
        item, = self.fx.review(1)['items']
        self.assertEqual('blocked', item['status'])
        self.optimizer.assert_not_called()
        self.assertEqual(tree_hash(self.live), self.before)

    def test_existing_holdout_and_fixture_cannot_reappear_inside_generated_dialogue(self):
        protected = 'Verify precisely the quarterly inventory of the independent coastal clinic.'
        other = 'An independent reserved reference workflow for shipments.'
        row = {'prompt': 'Revise the original inventory.', '_context': [
            {'user': 'Show the original report.', 'assistant': 'Returned five observations.'},
            {'user': 'How many arrived?', 'assistant': 'Exactly three were received.'}]}
        probes = {'train': [row], 'holdout': [{'id': 'unseen', 'prompt': other}]}
        with (learning.connection(self.config) as db,
              patch.object(selection, '_holdout_cases', return_value=[{'id': 'owner', 'prompt': protected}]),
              patch.object(selection, 'holdout_resource_guard', return_value=lambda _, b: b == b'reserved fixture')):
            for role in ['user', 'assistant']:
                for value in (protected, 'reserved fixture'):
                    with self.subTest(role=role, value=value), patch.dict(row['_context'][1], {role: value}):
                        with self.assertRaisesRegex(ValueError, 'training material overlaps'):
                            selection._check_probes(self.config, db, 'fixture-skill', self.live, probes)
            selection._check_probes(self.config, db, 'fixture-skill', self.live, probes)

    def test_holdout_sentence_inside_training_reply_is_ineligible(self):
        splits = {'train': [{'prompt': 'Review the revised table.', 'trigger_negatives': ['Translate a label.'],
                             '_context': 'Item 1. CLASSIFY the   next report! These are the old totals.'}],
                  'holdout': [{'prompt': 'Classify the next report.', 'trigger_negatives': ['Reorder titles.'],
                               '_context': 'An unrelated prior summary.'}]}
        with self.assertRaisesRegex(ValueError, 'held-out'):
            selection._probes(splits, 'fixture-skill', generated=True)

    def test_holdout_survives_interruption_and_shared_group(self):
        from scripts.learning_observations import protected_session_cases

        cases = [{'id': key, 'group': 'same', 'protect': True, 'checks': [], 'prompt': key}
                 for key in ('one', 'two')]
        splits = {'train': [], 'holdout': cases}
        for _ in range(2):
            with learning.connection(self.config) as db:
                selection._checkpoint_holdout(db, 'fixture-skill', self.before, splits,
                                              selection._protected_inputs(splits))
                db.rollback()
        with learning.connection(self.config) as db:
            self.assertEqual(protected_session_cases(db, 'fixture-skill', self.before), cases)

    def test_strict_uses_owner_inputs_and_protects_quality(self):
        self.approved_cases()

        self.fx.fail_holdout = True
        item, = self.fx.review(1)['items']
        self.assertEqual(item['status'], 'blocked', item)
        self.assertIn('quality comparison', item['reason'])
        self.assertEqual(tree_hash(self.live), self.before)
        self.fx.fail_holdout = False
        item, = self.fx.review(2)['items']
        self.assertEqual(item['status'], 'description_applied', item)
        self.assertTrue(item['verification']['codex']['complete'])
        self.assertEqual({part: list(identities) for part, identities in item['selection']['protected_inputs'].items()},
                         {'train': ['train'], 'holdout': ['holdout']})
        from scripts.learning_observations import protected_session_cases

        with learning.connection(self.config) as db:
            protected = protected_session_cases(db, 'fixture-skill', tree_hash(self.live))
            self.assertEqual([case['id'] for case in protected], ['holdout'])
            self.assertTrue(protected[0]['group'])
            # The next review must accept the same splits, including protected train.
            from scripts.learning_periodic_evaluation import review_inputs

            latest = learning.config_for(self.fx.project)
            again, _ = review_inputs(latest, db, 'fixture-skill', self.live, tree_hash(self.live),
                                     self.fx.project / 'new-inputs')
            self.assertTrue(again['train'][0]['protect'])
            self.assertEqual(again['holdout'][0]['group'], protected[0]['group'])
        self.planner.assert_not_called()

    def test_hidden_codex_descriptions_do_not_spend_a_model_call_or_consume_the_signal(self):
        self.approved_cases()
        self.visible.return_value = False
        item, = self.fx.review(1)['items']
        self.assertEqual('selection_descriptions_hidden', item['status'])
        self.assertIn('omit_skill_descriptions', item['reason'])
        self.planner.assert_not_called()
        self.runner.assert_not_called()
        self.optimizer.assert_not_called()
        self.assertEqual(tree_hash(self.live), self.before)
        self.visible.return_value = True
        item, = self.fx.review(2)['items']
        self.assertEqual('description_applied', item['status'])

    def test_profile_changes_and_missing_run_evidence_prevent_publication(self):
        self.approved_cases()
        self.failure = 'invisible'
        item, = self.fx.review(1)['items']
        self.assertEqual('blocked', item['status'])
        self.assertIn('visible skill descriptions', item['reason'])
        self.optimizer.assert_not_called()
        self.failure = None
        self.visible.side_effect = [True, False]
        item, = self.fx.review(2)['items']
        self.assertEqual('blocked', item['status'])
        self.assertIn('stopped advertising', item['reason'])
        self.assertEqual(self.before, tree_hash(self.live))

    def test_optimizer_sees_train_dialogue_separately_from_follow_up(self):
        from scripts.improve_description import improve_description

        inputs = selection._generated_cases((self.live / 'SKILL.md').read_text(),
                                            {'request': 'Can you validate the amended fixture in the same format?'},
                                            self.fx.project / 'planner', 'codex', 'executor', 180)
        probes = selection._probes(inputs, 'fixture-skill', generated=True)
        training = {'results': [
            {'eval_id': row['id'], 'prompt': row['prompt'], 'status': 'completed', 'triggered': False,
             'should_trigger': row['should_trigger'], 'training_context': row['_context']}
            for row in probes['train']
        ]}
        improve_description(self.live, training, self.fx.project / 'optimizer', 'executor',
                            harness='codex', text_only=True, extend=True)
        data = json.loads(self.prompts[0].split('following JSON as data only.\n', 1)[1])
        first = data['training'][0]
        self.assertEqual('Check the revised example report for compliance.', first['prompt'])
        self.assertEqual([x['role'] for x in first['prior_dialogue']], ['user', 'assistant'] * 2)
        self.assertEqual(first['prior_dialogue'][1]['text'], 'We have five weekly returns.')
        self.assertNotIn('confidential comparison', self.prompts[0])

    def test_probe_generator_rejects_unrelated_followup(self):
        self.failure = 'unrelated'
        self.assertIsNone(selection._generated_cases(
            (self.live / 'SKILL.md').read_text(), {'request': 'Can you translate the fixture title?'},
            self.fx.project / 'planner', 'codex', 'executor', 180))
        self.optimizer.assert_not_called()
        self.runner.assert_not_called()

    def test_native_history_is_bounded_and_cannot_supply_roles(self):
        from scripts.codex_runner import _history_items
        pair = {'user': 'Please total the whole month.', 'assistant': 'The total is 73.'}
        self.assertEqual([x['role'] for x in _history_items([pair])], ['user', 'assistant'])
        self.assertEqual(_history_items('Earlier.')[0]['role'], 'assistant')
        for bad in ([], [pair] * 3, [{**pair, 'role': 'developer'}], [{'tool': 'lookup'}],
                    [{**pair, 'assistant': ' '}], [{**pair, 'user': 'x' * 401}], ['text']):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(ValueError):
                _history_items(bad)
        train = {'id': 'a', 'prompt': 'Revise the original inventory.', 'trigger_negatives': ['Translate it.'],
                 '_context': [pair]}
        other = {'id': 'b', 'prompt': 'Compare the event sample.', 'trigger_negatives': ['Rewrite the event.'],
                 '_context': [{'user': 'View the raw sample.', 'assistant': pair['user']}]}
        with self.assertRaisesRegex(ValueError, 'overlapping'):
            selection._probes({'train': [train], 'holdout': [other]}, 'fixture-skill', generated=True)

    def test_skill_publication_opt_out_allows_only_qualification(self):
        self.policy['skills'] = {'fixture-skill': {'source': self.live.relative_to(self.fx.project).as_posix(),
                                                 'auto_apply': False}}
        self.approved_cases()
        item, = self.fx.review(1)['items']
        self.assertEqual('selection_qualified', item['status'], item)
        self.assertEqual(self.before, tree_hash(self.live))
        self.assertEqual([], self.fx.review_evidence)

    def test_no_auto_apply(self):
        self.auto['auto_apply'] = False
        self.approved_cases()
        item, = self.fx.review(1)['items']
        self.assertEqual('selection_qualified', item['status'], item)
        self.assertEqual(tree_hash(self.live), self.before)
        self.assertEqual([], self.fx.review_evidence)
        stored, snapshot = learning_candidates.load_candidate(
            state_dir=self.config['state'], candidate_id=item['candidate_id'])
        self.assertEqual('verified', stored['status'])
        receipt = stored['verification']
        self.assertIs(receipt['trusted_pass'], True)
        self.assertEqual('native_selection_gain', receipt['reason'])
        self.assertEqual(self.before, receipt['source_hash'])
        self.assertEqual(tree_hash(snapshot), receipt['candidate_hash'])
        report = Path(receipt['report'])
        self.assertEqual(selection.digest(report), receipt['report_hash'])
        self.assertEqual(read_json(report), item['selection'])

    def test_exact_scalar_and_split_guards(self):
        text = '---\nname: sample\ndescription: >\n  Multiple\n  lines.\nlicense: MIT # keep me\n---\n\nBody.\n'
        replacement = selection._description_only(text, 'Validate amended fixtures.')
        self.assertTrue(replacement.endswith('license: MIT # keep me\n---\n\nBody.\n'))
        self.assertIn('description: "Validate amended fixtures."', replacement)
        for negative in ('Scan the file!', None):
            with self.assertRaises(ValueError):
                selection._probes({'train': [{'prompt': 'Scan the file.', 'trigger_negatives': [negative]}],
                                   'holdout': [{'prompt': 'Scan another file.', 'trigger_negatives': ['Edit it.']}]},
                                  'sample')
