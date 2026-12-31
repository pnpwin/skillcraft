"""Periodic Learning integrates approved inputs, publication history and a guarded successor."""
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from scripts import learning, learning_candidates as candidates, learning_periodic as periodic
from scripts.utils import digest, load_evals, tree_hash, write_json
from tests.revision_review_fixtures import approved_review_response


class PeriodicReviewTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.dict(os.environ, {'HOME': str(self.home)}))
        self.project = self.home / 'project'
        self.project.mkdir()
        self.live = self.project / '.agents' / 'skills' / 'fixture-skill'
        self.live.parent.mkdir(parents=True)
        for scenario in ('train', 'holdout'):
            write_json(self.project / f'{scenario}.json', {'evals': [{
                'id': scenario, 'prompt': f'Complete the separate {scenario} fixture.',
                'checks': [{'type': 'contains', 'text': f'Contains required literal for {scenario}', 'file': '_response.txt',
                            'value': 'correct'}],
            }]})
        self.policy = {
            'schema_version': 1, 'enabled': True, 'selection': 'all',
            'defaults': {'repeats': 1},
            'automation': {
                'create': True, 'improve': True, 'auto_apply': True, 'ab_before_apply': True,
                'harnesses': {'codex': {'model': 'executor'}},
                'cases': {'fixture-skill': {'train': 'train.json', 'holdout': 'holdout.json'}},
                'periodic_review': {'mode': 'improve'},
            },
        }
        self.enroll()
        self.quality_calls = []
        self.optimizer_calls = []
        self.review_evidence = []
        self.fail_holdout = False
        self.change_during_verification = False

    def enroll(self):
        write_json(self.project / learning.CONFIG, self.policy)
        self.assertEqual(learning.main(['enable', str(self.project)]), 0)

    def skill(self, path, body):
        path.mkdir(parents=True, exist_ok=True)
        text = f'---\nname: fixture-skill\ndescription: Help with synthetic validation fixtures.\n---\n\n{body}\n'
        (path / 'SKILL.md').write_text(text, encoding='utf-8')
        return path

    def publish(self, body):
        config = learning.config_for(self.project)
        proposal = self.skill(self.home / 'proposal', body)
        cid = candidates.stage_candidate(
            content_path=proposal, state_dir=config['state'], project_root=self.project, name='fixture-skill',
            kind='revision' if self.live.exists() else 'new', source_path=self.live if self.live.exists() else None,
        )['id']
        return candidates.apply_candidate(candidate_id=cid, state_dir=config['state'], project_root=self.project,
                                          manual=True)

    def publish_with_script(self, body, script):
        config = learning.config_for(self.project)
        proposal = self.skill(self.home / 'proposal-with-script', body)
        script_path = proposal / 'scripts' / 'check.sh'
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text(script, encoding='utf-8')
        cid = candidates.stage_candidate(
            content_path=proposal, state_dir=config['state'], project_root=self.project, name='fixture-skill',
            kind='revision' if self.live.exists() else 'new', source_path=self.live if self.live.exists() else None,
        )['id']
        with patch('scripts.learning_promotion.verify_code', return_value=True):
            return candidates.apply_candidate(candidate_id=cid, state_dir=config['state'], project_root=self.project,
                                              manual=True)

    def quality(self, skill, evals, workspace, model, *, previous=None, repeats=1, **kwargs):
        self.quality_calls.append((tree_hash(skill), tree_hash(previous) if previous else None))
        cases = load_evals(evals)
        arms = {'without_skill': None, 'with_skill': skill}
        if previous:
            arms['previous_skill'] = previous
        runs = []
        for arm, path in arms.items():
            text = (path / 'SKILL.md').read_text(encoding='utf-8') if path else ''
            for case in cases:
                for repeat in range(1, repeats + 1):
                    run = workspace / f'eval-{case["id"]}' / arm / f'run-{repeat:03d}'
                    passed = 'Use the word correct' in text
                    if self.fail_holdout and 'verify-' in workspace.name and arm == 'with_skill':
                        passed &= case['id'] != 'holdout'
                    grade = {'evaluation_complete': True, 'expectations': [
                        {'text': case['checks'][0]['text'], 'passed': passed, 'source': 'deterministic'},
                    ]}
                    rubric = {key: None for key in
                              ('expectations', 'assertions', 'checks', 'expected_output', 'required_evidence')}
                    write_json(run / 'grading.json', grade)
                    write_json(run / 'rubric.json', rubric)
                    write_json(run / 'grading-manifest.json', {
                        'status': 'completed', 'result_sha256': sha256((run / 'grading.json').read_bytes()).hexdigest(),
                        'rubric_hash': sha256(json.dumps(rubric, sort_keys=True, ensure_ascii=False,
                                                         separators=(',', ':')).encode()).hexdigest(),
                    })
                    runs.append({'configuration': arm, 'included': True, 'status': 'completed', 'quality_complete': True})
        report = {'errors': 0, 'validation_errors': [], 'runs': runs, 'metadata': {
            'controlled_requested': True, 'environment_consistent': True, 'repeats': repeats, 'evals': cases,
            'candidate_hash': candidates._evaluation_hash(skill),
            'configurations': {name: {'snapshot_hash': candidates._evaluation_hash(path) if path else None}
                               for name, path in arms.items()},
        }, 'deltas': {arm: {'paired_pass_rate': {'n': len(cases) * repeats}, 'excluded_pairs': []}
                      for arm in arms.keys() - {'with_skill'}}}
        write_json(workspace / 'benchmark.json', report)
        if self.change_during_verification and 'verify-' in workspace.name:
            self.skill(self.live, 'The owner changed the installed skill.')
        return report

    def no_change(self, prompt, output, *args, **kwargs):
        self.optimizer_calls.append(prompt)
        write_json(output / 'response.txt', {'rationale': 'No safe fix.', 'changes': []})
        return {'status': 'completed'}

    def optimize(self, prompt, output, model, **kwargs):
        self.optimizer_calls.append(prompt)
        self.assertNotIn('Complete the separate holdout fixture', prompt)
        draft = (self.live / 'SKILL.md').read_text(encoding='utf-8')
        write_json(output / 'response.txt', {'rationale': 'Restore the required literal.',
                                             'changes': [{'path': 'SKILL.md', 'content': draft + '\nUse the word correct.\n'}]})
        return {'status': 'completed'}

    def review(self, review_id, *, approved_binary=None):
        config = learning.config_for(self.project)
        self.assertIsNotNone(config)
        def html(workspace):
            path = workspace / 'review.html'
            path.write_text('<p>Fixture audit</p>')
            return path

        def catalog_probe(*_args):
            if approved_binary is not None:
                staged = Path(os.environ['SKILLCRAFT_CODEX'])
                self.assertNotEqual(staged, approved_binary)
                self.assertEqual(staged.read_bytes(), approved_binary.read_bytes())
            return lambda source, *, harness: {
                'harness': harness, 'path': str(source), 'hash': tree_hash(source), 'enabled': True}

        def revision_review(prompt, output, *_args, **_kwargs):
            self.assertIs(_kwargs.get('text_only'), True, 'Automated revision review must use only the supplied diff')
            self.review_evidence.append(json.loads(prompt.split('\n', 1)[1])['task_evidence'])
            result = approved_review_response(prompt, output)
            write_json(output / 'run.json', {'status': 'completed', 'harness': 'codex'})
            write_json(output / 'usage.json', {'executor': {'total_tokens': 31}})
            return result

        with (learning.connection(config) as db,
              patch('scripts.learning_periodic_evaluation.require_model_consent'),
              patch('scripts.learning_periodic.require_model_consent'),
              patch('scripts.learning_periodic_evaluation.run_quality', side_effect=self.quality),
              patch('scripts.learning_periodic_evaluation.render_quality_review', side_effect=html),
              patch('scripts.learning_periodic.run_model', side_effect=self.optimize),
              patch('scripts.learning_worker.run_model', side_effect=revision_review),
              patch('scripts.learning_candidates.native_catalog_probe', side_effect=catalog_probe)):
            return periodic.run_review(config, db, review_id)

    def test_periodic_audit_waits_before_opening_a_workspace_and_resumes_once(self):
        from scripts import learning_dispatch

        self.policy['automation']['periodic_review'] = {
            'mode': 'audit', 'harnesses': {'opencode': {'model': 'fixture/offline'}}}
        self.enroll()
        self.publish('Use the word correct.')
        config = learning.config_for(self.project)
        with (learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True),
              patch('scripts.scheduler_opencode.snapshot_command', side_effect=RuntimeError)):
            report = self.review(1)
            self.assertEqual('opencode_unavailable', report['status'])
            self.assertFalse(report['items'][0].get('finished'))
            self.assertEqual([], self.quality_calls)
            self.assertFalse(list((config['state'] / 'periodic-reviews/1').rglob('audit-opencode')))

        def disconnected(skill, evals, workspace, *args, **kwargs):
            learning_dispatch.start_preparation(workspace / 'pilot/case/with_skill', 'a' * 32)
            raise learning_dispatch.Deferred('opencode_unavailable')

        with (learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True),
              patch.object(self, 'quality', side_effect=disconnected)):
            self.assertEqual('opencode_unavailable', self.review(1)['status'])
        self.assertEqual('done', self.review(1)['status'])
        self.assertTrue(self.review(1)['items'][0]['finished'])
        self.assertEqual(1, len(self.quality_calls))

    def test_periodic_partial_comparison_is_not_sent_again_in_the_next_window(self):
        from scripts import learning_dispatch

        self.policy['automation']['periodic_review'] = {
            'mode': 'audit', 'harnesses': {'opencode': {'model': 'fixture/offline'}}}
        self.enroll()
        self.publish('Use the word correct.')

        def disconnected(skill, evals, workspace, *args, **kwargs):
            folder = workspace / 'pilot/case/with_skill'
            learning_dispatch.start_preparation(folder, 'b' * 32)
            (folder / 'request.pending.json').replace(folder / 'request.json')
            raise learning_dispatch.Deferred('opencode_unavailable')

        with patch.object(self, 'quality', side_effect=disconnected) as quality:
            first = self.review(1)['items'][0]
            self.assertEqual('empty', self.review(2)['status'])
            self.assertEqual('awaiting_checks', first['status'])
            quality.assert_called_once()

    def test_periodic_script_audit_retries_only_before_first_admission(self):
        from scripts import learning_dispatch
        from scripts.learning_periodic_evaluation import evaluate_static

        config = learning.config_for(self.project)
        workspace = config['state'] / 'periodic-reviews/1/audit-opencode'
        folder = workspace / 'runs/case/with_skill'

        def disconnected(*args, **kwargs):
            learning_dispatch.start_preparation(folder, 'b' * 32)
            if issued:
                (folder / 'request.pending.json').replace(folder / 'request.json')
            raise learning_dispatch.Deferred('opencode_unavailable')

        with (learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True),
              patch('scripts.learning_script_ab.evaluate_static_pair', side_effect=disconnected) as compare):
            for issued in (False, True):
                with self.assertRaises(ValueError if issued else learning_dispatch.Deferred):
                    evaluate_static(config, 'fixture-skill', {}, [], workspace, 'opencode',
                                    {'model': 'fixture/offline'}, repeats=1, timeout=1, fixture_base=self.project)
                self.assertEqual(issued, workspace.exists())
            self.assertTrue((folder / 'request.json').is_file())
            self.assertEqual(2, compare.call_count)

    def test_pin_defers_automatic_replacement_until_unpinned(self):
        from scripts.learning_curator import dispatch

        self.policy['automation']['periodic_review']['max_skills_per_batch'] = 1
        self.enroll()
        self.publish('Use the word correct.')
        self.review(1)
        broken = self.publish('Use the word incorrect.')
        source = self.live.relative_to(self.project).as_posix()
        dispatch('pin', root=self.project, skill=self.live.name, source=source)
        pinned = self.review(2)['items'][0]
        self.assertEqual(tree_hash(self.live), broken['candidate_hash'])
        self.assertEqual(pinned['status'], 'pinned')
        self.assertTrue(pinned['regressions'])
        self.assertEqual(self.optimizer_calls, [])
        other = self.skill(self.live.with_name('other-skill'), 'Report the count.') / 'SKILL.md'
        other.write_text(other.read_text().replace('name: fixture-skill', 'name: other-skill'))
        self.assertEqual(self.review(3)['items'][0]['name'], 'other-skill')
        dispatch('unpin', root=self.project, skill=self.live.name)
        self.assertEqual(self.review(4)['items'][0]['status'], 'applied')
        self.assertNotEqual(tree_hash(self.live), broken['candidate_hash'])
        self.assertEqual(len(self.optimizer_calls), 1)

    def test_pin_after_exchange_completes_the_interrupted_catalog_check(self):
        from scripts.learning_curator import dispatch

        self.publish('Use the word correct.')
        self.review(1)
        broken = self.publish('Use the word incorrect.')
        with (patch.object(candidates, 'verify_catalog', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.review(2)
        installed = tree_hash(self.live)
        self.assertNotEqual(installed, broken['candidate_hash'])
        dispatch('pin', root=self.project, skill=self.live.name, source=self.live.relative_to(self.project).as_posix())
        with patch.object(candidates, 'verify_catalog', wraps=candidates.verify_catalog) as verify:
            result = self.review(2)['items'][0]
        self.assertEqual(result['status'], 'applied', result.get('reason'))
        verify.assert_called_once()
        self.assertEqual(tree_hash(self.live), installed)
        self.assertEqual(len(self.optimizer_calls), 1)

    def test_pin_during_revision_review_preserves_live_tree_and_allows_manual_apply(self):
        from scripts.learning_curator import dispatch

        self.publish('Use the word correct.')
        self.review(1)
        broken = self.publish('Use the word incorrect.')

        approve = approved_review_response

        def late_pin(*args, **kwargs):
            decision = approve(*args, **kwargs)
            dispatch('pin', root=self.project, skill=self.live.name,
                     source=self.live.relative_to(self.project).as_posix())
            return decision

        with patch(__name__ + '.approved_review_response', side_effect=late_pin):
            item = self.review(2)['items'][0]
        self.assertEqual(tree_hash(self.live), broken['candidate_hash'])
        self.assertEqual(item['status'], 'blocked')
        self.assertIn('pinned', item['reason'])
        self.assertEqual(len(self.review_evidence), 1)
        manual = self.publish('Explicit owner revision.')
        self.assertEqual(tree_hash(self.live), manual['candidate_hash'])

    def interrupt_audit(self, review_id):
        with (patch.object(periodic, '_review_item', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.review(review_id)
        return learning.config_for(self.project)['state'] / 'periodic-reviews' / str(review_id) / 'cohort.json'

    def interrupt_exchange(self):
        self.publish('Use the word correct.')
        self.review(1)
        previous = self.publish('Use the word incorrect.')
        with (patch.object(candidates, 'verify_catalog', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.review(2)
        self.assertNotEqual(tree_hash(self.live), previous['candidate_hash'])
        train = self.project / 'train.json'
        train.write_text(train.read_text().replace('separate', 'updated'))
        self.enroll()
        return previous['candidate_hash']

    def test_stale_review_restores_only_the_unconfirmed_exchange(self):
        previous = self.interrupt_exchange()
        calls = len(self.quality_calls), len(self.optimizer_calls)
        with patch.object(candidates, 'rollback_candidate', wraps=candidates.rollback_candidate) as restore:
            report = self.review(2)
            self.assertEqual('stale_inputs', report['status'])
            self.assertEqual(previous, tree_hash(self.live))
            self.assertEqual('publication_restored', report['items'][0]['status'])
            self.review(2)
            restore.assert_called_once()
        self.assertEqual(calls, (len(self.quality_calls), len(self.optimizer_calls)))

    def test_stale_review_preserves_owner_edits_after_exchange(self):
        self.interrupt_exchange()
        self.skill(self.live, 'Owner changed the installed copy.')
        edited = tree_hash(self.live)
        report = self.review(2)
        self.assertEqual('stale_inputs', report['status'])
        self.assertEqual(edited, tree_hash(self.live))
        self.assertEqual('needs_review', report['items'][0]['status'])

    def test_stale_review_never_undoes_a_pin(self):
        from scripts.learning_curator import dispatch

        self.interrupt_exchange()
        installed = tree_hash(self.live)
        dispatch('pin', root=self.project, skill=self.live.name, source=self.live.relative_to(self.project).as_posix())
        with patch.object(candidates, 'rollback_candidate') as restore:
            self.assertEqual('needs_review', self.review(2)['items'][0]['status'])
            self.assertEqual('needs_review', self.review(2)['items'][0]['status'])
            restore.assert_not_called()
        self.assertEqual(installed, tree_hash(self.live))

    def test_changed_case_approval_closes_the_old_selection(self):
        self.publish('Use the word correct.')
        cohort = self.interrupt_audit(1)
        frozen = cohort.read_bytes()
        train = self.project / 'train.json'
        train.write_text(train.read_text().replace('separate', 'updated'))
        self.enroll()
        with patch.object(periodic, 'review_inputs') as prepare:
            self.assertEqual('stale_inputs', self.review(1)['status'])
            prepare.assert_not_called()
        self.assertEqual(frozen, cohort.read_bytes())
        self.assertEqual('audited', self.review(2)['items'][0]['status'])
        self.assertEqual('empty', self.review(3)['status'])
        self.assertEqual(1, len(self.quality_calls))

    def test_changed_validation_fixture_and_legacy_selection_need_a_fresh_review(self):
        self.publish('Use the word correct.')
        self.policy['automation'].pop('cases')
        self.policy['skills'] = {self.live.name: {'train': 'train.json', 'holdout': 'holdout.json'}}
        fixture = self.project / 'notes.txt'
        fixture.write_text('first')
        held = self.project / 'holdout.json'
        data = json.loads(held.read_text())
        data['evals'][0]['files'] = [{'source': str(fixture), 'destination': 'notes.txt'}]
        write_json(held, data)
        self.enroll()
        self.interrupt_audit(1)
        fixture.write_text('second')
        self.enroll()
        self.assertEqual('stale_inputs', self.review(1)['status'])
        legacy = self.interrupt_audit(2)
        selection = json.loads(legacy.read_text())
        del selection['approval_hash']
        write_json(legacy, selection)
        self.assertEqual('stale_inputs', self.review(2)['status'])
        self.assertFalse(self.quality_calls)
        self.assertEqual('audited', self.review(3)['items'][0]['status'])
        self.assertEqual(1, len(self.quality_calls))

    def test_approval_withdrawn_while_checking_the_installed_version(self):
        self.withdraw_restore('installed')

    def test_approval_withdrawn_while_preparing_a_restore(self):
        self.withdraw_restore('copy')

    def withdraw_restore(self, point):
        from scripts import learning_dispatch, learning_promotion
        from scripts.learning_scheduler_registry import InspectionStopped

        previous = self.interrupt_exchange()
        installed = tree_hash(self.live)
        config = learning.config_for(self.project)
        marker = config['state'] / 'enabled'
        held = marker.with_name('withheld')
        rollback = learning_promotion.rollback
        read, copy = Path.read_bytes, shutil.copy2
        after = []

        def watch(path):
            data = read(path)
            if held.exists() and path.name == 'SKILL.md':
                after.append('read')
            elif point == 'installed' and path == self.live / 'SKILL.md':
                marker.rename(held)
            return data

        def snapshot(source, target, **kwargs):
            if held.exists():
                after.append('copy')
            result = copy(source, target, **kwargs)
            if point == 'copy' and marker.exists():
                marker.rename(held)
            return result

        def interrupt(*args, **kwargs):
            with patch.object(Path, 'read_bytes', watch), patch.object(shutil, 'copy2', snapshot):
                return rollback(*args, **kwargs)

        before = set((config['state'] / 'promotion').glob('*/snapshots/*'))
        with (learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True),
              patch.object(learning_promotion, 'rollback', side_effect=interrupt), self.assertRaises(InspectionStopped)):
            self.review(2)
        self.assertTrue(held.exists())
        self.assertEqual(installed, tree_hash(self.live))
        self.assertEqual(after, [])
        self.assertEqual(before, set((config['state'] / 'promotion').glob('*/snapshots/*')))
        held.rename(marker)
        self.assertEqual('publication_restored', self.review(2)['items'][0]['status'])
        self.assertEqual(previous, tree_hash(self.live))

    def test_withdrawal_after_the_selected_train_manifest_stops_before_fixtures(self):
        self.interrupt_inputs('manifest')

    def test_withdrawal_in_skill_validation_stops_before_the_holdout(self):
        self.interrupt_inputs('validation')

    def test_withdrawal_after_the_first_fixture_copy_stops_before_hashing_it(self):
        self.interrupt_inputs('copy')

    def test_withdrawal_between_evidence_queries_stops_before_protected_cases(self):
        self.interrupt_inputs('evidence')

    def test_temporarily_missing_validation_fixture_keeps_the_same_review(self):
        self.interrupt_inputs('missing')

    def test_withdrawal_between_runner_fixture_copies_resumes_the_audit(self):
        self.interrupt_inputs('runner')

    def test_interrupted_fixture_named_like_a_request_is_still_only_input(self):
        self.interrupt_inputs('runner', destination='request.pending.json')

    def test_missing_frozen_fixture_does_not_finish_the_selected_review(self):
        self.interrupt_inputs('frozen-missing')

    def test_missing_evaluation_manifest_does_not_finish_the_selected_review(self):
        self.interrupt_inputs('missing-evals')

    def test_missing_approved_dataset_during_runner_consent_does_not_seal_a_result(self):
        self.interrupt_inputs('missing-at-consent')

    def test_explicit_review_identifies_a_missing_dataset_without_claiming_approval_changed(self):
        self.publish('Use the word correct.')
        self.interrupt_audit(1)
        (self.project / 'train.json').unlink()
        item, = self.review(1)['items']
        self.assertEqual(item['status'], 'blocked')
        self.assertIn('train.json', item['reason'])
        self.assertEqual(self.quality_calls, [])

    def test_absent_approved_dataset_inside_live_skill_pauses_instead_of_finishing_as_an_edit(self):
        from scripts import learning_dispatch
        from scripts.learning_scheduler_registry import InspectionStopped

        proposal = self.home / 'proposal'
        proposal.mkdir()
        shutil.copy2(self.project / 'train.json', proposal / 'train.json')
        self.publish('Use the word correct.')
        dataset = self.live / 'train.json'
        skills = self.policy['skills'] = self.policy['automation'].pop('cases')
        skills['fixture-skill']['train'] = dataset.relative_to(self.project).as_posix()
        self.enroll()
        cohort = self.interrupt_audit(1)
        frozen = cohort.read_bytes()
        config = learning.config_for(self.project)
        dataset.rename(self.home / 'withheld')
        with (learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True),
              patch('scripts.learning_periodic_evaluation.run_quality') as run,
              self.assertRaises(InspectionStopped)):
            periodic.run_review(config, db, 1)
        run.assert_not_called()
        (self.home / 'withheld').rename(dataset)
        self.assertEqual(frozen, cohort.read_bytes())
        self.assertEqual('audited', self.review(1)['items'][0]['status'])
        self.assertEqual('empty', self.review(2)['status'])
        self.assertEqual(len(self.quality_calls), 1)

    def test_interrupted_launch_does_not_seal_an_incomplete_benchmark(self):
        self.interrupt_inputs('launch')

    def test_withdrawal_during_last_manifest_read_prevents_the_native_grant(self):
        from scripts import learning_dispatch
        from scripts.learning_scheduler_registry import InspectionStopped
        from scripts.runtime import model_consent

        self.publish('Use the word correct.')
        config = learning.config_for(self.project)
        enabled = config['state'] / 'enabled'
        reads, grants = [], []
        read = Path.read_bytes

        def capture(path):
            data = read(path)
            if path == self.project / 'holdout.json':
                reads.append(path)
                if len(reads) == 2:
                    enabled.rename(enabled.with_name('withheld'))
            return data

        with learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True):
            reader = periodic.review_reader(config, db)
            worker = learning_dispatch.current()
            with (model_consent(lambda: periodic._require_current(config, reader=reader)),
                  patch.object(worker, 'demand', return_value=False), patch.object(Path, 'read_bytes', capture),
                  self.assertRaises(InspectionStopped)):
                worker.grant(lambda: grants.append(True))
        self.assertEqual(len(reads), 2)
        self.assertEqual(grants, [])

    def interrupt_inputs(self, point, *, destination=None):
        from scripts import learning_dispatch
        from scripts.learning_scheduler_registry import InspectionStopped

        self.publish('Use the word correct.')
        auto = self.policy['automation']
        auto.update(auto_apply=False, periodic_review={'mode': 'audit'})
        if point in {'validation', 'missing'}:
            self.policy['skills'] = auto.pop('cases')
        for split in ('train', 'holdout'):
            fixture = self.project / f'{split}.txt'
            write_json(fixture, {'example': split})
            path = self.project / f'{split}.json'
            data = json.loads(path.read_text())
            data['evals'][0]['files'] = [{'source': str(fixture), 'destination': destination or fixture.name}]
            write_json(path, data)
        self.enroll()
        cohort = self.interrupt_audit(1)
        frozen = cohort.read_bytes()
        config = learning.config_for(self.project)
        watched = self.project / 'train.txt' if point == 'missing' else config['state'] / 'enabled'
        if point == 'missing-at-consent':
            watched = self.project / 'train.json'
        held = watched.with_name('withheld')
        after = []
        prepare, read, copy = periodic.review_inputs, Path.read_bytes, shutil.copy2
        original_open = Path.open

        def opening(path, *args, **kwargs):
            if point == 'missing-evals' and path.name == 'evals.json' and path.exists() and not args:
                raise FileNotFoundError('Frozen manifest unavailable')
            if held.exists() and path.name == destination and 'snapshots' in path.parts:
                after.append(path.name)
            return original_open(path, *args, **kwargs)

        def observe(path):
            if held.exists() and path.name in {'holdout.json', 'train.txt', 'holdout.txt'}:
                after.append(path.name)
            data = read(path)
            if path.name == 'train.json' and point in {'manifest', 'validation'} and watched.exists():
                watched.rename(held)
            return data

        def copying(src, dst, **kwargs):
            if held.exists():
                after.append('copy')
            if point == 'frozen-missing' and 'audit-codex' in dst.parts:
                raise FileNotFoundError('Frozen input unavailable')
            result = copy(src, dst, **kwargs)
            if (point == 'copy' or point == 'runner' and 'audit-codex' in dst.parts) and watched.exists():
                watched.rename(held)
            return result

        def trace(sql):
            if 'FROM evidence WHERE' in sql or 'FROM protected_session_cases' in sql:
                if held.exists():
                    after.append('query')
                elif point == 'evidence':
                    watched.rename(held)

        def selected(*args):
            if point == 'missing':
                watched.rename(held)
            db.set_trace_callback(trace)
            try:
                with patch.object(Path, 'read_bytes', observe):
                    return prepare(*args)
            finally:
                db.set_trace_callback(None)

        def before_launch(*args, **kwargs):
            if watched.exists():
                watched.rename(held)
            if point == 'missing-at-consent':
                periodic._require_current(config, reader=periodic.review_reader(config, db))
            raise InspectionStopped

        with (learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True),
              patch.object(periodic, 'review_inputs', side_effect=selected),
              patch.object(Path, 'open', opening),
              patch.object(shutil, 'copy2', copying),
              patch('scripts.run_quality_eval.run_model', side_effect=before_launch) as launch,
              patch('scripts.learning_periodic_evaluation.render_quality_review', side_effect=OSError),
              self.assertRaises(InspectionStopped)):
            periodic.run_review(config, db, 1)
        self.assertEqual(launch.call_count, int(point in {'launch', 'missing-at-consent'}))
        self.assertEqual(held.exists(), point not in {'frozen-missing', 'missing-evals'})
        self.assertEqual(after, [])
        self.assertFalse(list(cohort.parent.rglob('benchmark.json')))
        if point in {'evidence', 'manifest', 'missing', 'copy', 'validation'}:
            self.assertFalse(list(cohort.parent.rglob('evals.json')))
        self.assertEqual(frozen, cohort.read_bytes())
        if held.exists():
            held.rename(watched)
        self.assertEqual('audited', self.review(1)['items'][0]['status'])
        self.assertEqual('empty', self.review(2)['status'])
        self.assertEqual(len(self.quality_calls), 1)

    def test_same_approval_resumes_after_temporary_loss(self):
        from scripts import learning_dispatch

        self.publish('Use the word correct.')
        cohort = self.interrupt_audit(1)
        frozen = cohort.read_bytes()
        config = learning.config_for(self.project)
        train = self.project / 'train.json'
        moved = train.rename(self.project / 'unavailable')
        with (learning.connection(config) as db, learning_dispatch.automatic(config, db, background=True),
              self.assertRaises(learning_dispatch.Deferred)):
            self.review(1)
        self.assertEqual(frozen, cohort.read_bytes())
        moved.rename(train)
        self.enroll()
        self.assertEqual('audited', self.review(1)['items'][0]['status'])
        self.assertEqual('empty', self.review(2)['status'])
        self.assertEqual(1, len(self.quality_calls))

    def test_input_change_preserves_a_finished_audit(self):
        self.publish('Use the word correct.')
        save = periodic._write_report

        def stop_after_commit(directory, report):
            save(directory, report)
            if report['items'][0].get('finished'):
                raise KeyboardInterrupt

        with patch.object(periodic, '_write_report', side_effect=stop_after_commit), self.assertRaises(KeyboardInterrupt):
            self.review(1)
        held = self.project / 'holdout.json'
        held.write_text(held.read_text().replace('separate', 'updated'))
        self.enroll()
        report = self.review(1)
        self.assertEqual('stale_inputs', report['status'])
        self.assertTrue(report['items'][0]['finished'])
        self.assertEqual('audited', report['items'][0]['status'])
        self.assertEqual('empty', self.review(2)['status'])
        self.assertEqual(1, len(self.quality_calls))

    def test_owner_opt_out_cancels_frozen_reconsideration_before_new_calls(self):
        from scripts.learning_defaults import PREFERENCES

        self.policy['automation']['reflect'] = True
        self.enroll()
        self.publish('Use the word correct.')
        self.assertEqual('done', self.review(1)['status'])
        self.assertTrue(self.quality_calls)
        self.quality_calls.clear()
        # Simulate eviction of the completed audit so any resumed evaluation needs a new call.
        state = learning.config_for(self.project)['state']
        for pointer in (state / 'periodic-reviews/artifacts').glob('*/codex.json'):
            pointer.unlink()
        with patch.object(periodic, '_evidence', return_value=[{'note': 'new correction'}]):
            with (patch.object(periodic, '_review_item', side_effect=KeyboardInterrupt),
                  self.assertRaises(KeyboardInterrupt)):
                self.review(2)
            write_json(self.home / PREFERENCES, {'continuous_learning': False})
            resumed = self.review(2)
            self.assertEqual([], self.quality_calls)
            self.assertEqual('stale_policy', resumed['status'])
            self.assertEqual('empty', self.review(3)['status'])
        self.publish('Always use the word correct.')
        self.assertEqual('done', self.review(4)['status'])
        self.assertTrue(self.quality_calls)

    def test_exact_exclusion_skips_periodic_plans_and_saved_cohort_retries(self):
        self.policy['exclude'] = ['fixture-skill']
        self.enroll()
        config = learning.config_for(self.project)
        event = {'name': 'fixture-skill', 'event_id': 'published-event', 'origin': 'manual',
                 'created_at': '2026-01-01T00:00:00Z', 'before_hash': None, 'before_path': None,
                 'after_hash': 'published-hash', 'after_path': str(self.live)}
        group = {'target': str(self.live), 'events': [event]}

        directory = config['state'] / 'periodic-reviews' / '8'
        directory.mkdir(parents=True, exist_ok=True)
        write_json(directory / 'cohort.json', {
            'plans': [{'name': 'fixture-skill', 'target': str(self.live),
                       'latest': {'after_hash': 'published-hash'},
                       'start': {'before_hash': None, 'before_path': None},
                       'events': ['published-event']}],
            'policy_hash': config['fingerprint'],
            'approval_hash': periodic.approval_hash(config),
        })

        with (learning.connection(config) as db,
              patch('scripts.learning_periodic.list_pending_publications', return_value=[group]) as publications,
              patch('scripts.learning_periodic._evidence') as evidence):
            periodic._ensure_review_state(db)
            self.assertEqual([], periodic._plans(config, db, config['automation']['periodic_review']))
            evidence.assert_not_called()
            publications.reset_mock()
            report = periodic.run_review(config, db, 8)
            publications.assert_not_called()

        self.assertEqual('blocked', report['items'][0]['status'])
        self.assertIn('excluded', report['items'][0]['reason'])
        self.assertEqual([], self.quality_calls)
        self.assertEqual([], self.optimizer_calls)

    def test_managed_default_review_skips_ab_and_queues_only_version_bound_corrections(self):
        self.policy['automation']['ab_before_apply'] = False
        self.policy['automation']['reflect'] = True
        self.enroll()
        published = self.publish('Use the word correct.')
        config = learning.config_for(self.project)
        config['managed_defaults'] = True
        config['activity_v1'] = True
        config['automation']['reflect'] = True
        from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA

        with learning.connection(config) as db:
            db.executescript(OBSERVATION_SCHEMA)
            for case_id, session in (('train', 'approved'), ('holdout', 'protected')):
                details = {'prompt': 'Prepare the separate fixture report.', 'review_turn': 'feedback',
                           'answer': 'Preserve the expected rule.'}
                db.execute(
                    'INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,independent,'
                    'excerpt,case_id,details) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                    (session, 'codex', session, 'final', 'correction', 'fixture-topic', 'fixture-skill',
                     published['candidate_hash'], session, 'Always preserve the verified rule for this task.',
                     case_id, json.dumps(details)),
                )
            with patch('scripts.learning_periodic.evaluate', side_effect=AssertionError('A/B must not run')), \
                 patch('scripts.learning_periodic.evaluate_static', side_effect=AssertionError('A/B must not run')), \
                 patch('scripts.learning_periodic.run_model', side_effect=AssertionError('models must not run')):
                report = periodic.run_review(config, db, 20, reload_config=lambda: config)
                self.assertEqual('reviewed_evidence', report['items'][0]['status'])
                self.assertEqual('published_evidence', report['items'][0]['review_kind'])
                self.assertEqual(0, report['items'][0]['ab_calls'])
                self.assertEqual('enqueued', report['items'][0]['reflect_queue']['status'])
                self.assertEqual(1, report['items'][0]['reflect_queue']['enqueued'])
                self.assertEqual(0, report['items'][0]['reflect_queue']['duplicates'])
                queued = db.execute('SELECT row_ids FROM after_turn_queue').fetchall()
                self.assertEqual(1, len(queued))
                self.assertIn('1', queued[0]['row_ids'])
                plan = json.loads((config['state'] / 'periodic-reviews' / '20' / 'cohort.json').read_text())['plans'][0]
                duplicate = {'name': 'fixture-skill', 'target': str(self.live), 'active_hash': published['candidate_hash']}
                periodic._review_evidence(config, db, plan, duplicate, lambda: config)
                self.assertEqual('duplicate', duplicate['reflect_queue']['status'])
                self.assertEqual(1, duplicate['reflect_queue']['duplicates'])
        self.assertEqual([], self.quality_calls)
        self.assertEqual([], self.optimizer_calls)

    def test_managed_default_saved_cohort_refuses_new_exclusion(self):
        self.publish('Use the word correct.')
        self.policy['exclude'] = ['fixture-skill']
        self.enroll()
        config = learning.config_for(self.project)
        config['managed_defaults'] = True
        event = {'name': 'fixture-skill', 'event_id': 'managed-event', 'origin': 'manual',
                 'created_at': '2026-01-01T00:00:00Z', 'before_hash': None, 'before_path': None,
                 'after_hash': tree_hash(self.live), 'after_path': str(self.live)}
        plan = {'name': 'fixture-skill', 'target': str(self.live), 'latest': event,
                'start': event, 'events': ['managed-event'], 'evidence': []}
        config['excluded_skills'] = ['fixture-skill']
        entry = {'name': 'fixture-skill'}
        with learning.connection(config) as db:
            with self.assertRaisesRegex(ValueError, 'excluded'):
                periodic._review_evidence(config, db, plan, entry, lambda: config)

    def test_managed_default_refuses_changed_frozen_snapshot(self):
        published = self.publish('Use the word correct.')
        config = learning.config_for(self.project)
        config['managed_defaults'] = True
        snapshot = config['state'] / 'periodic-reviews' / 'source-snapshot'
        import shutil
        shutil.copytree(self.live, snapshot)
        event = {'name': 'fixture-skill', 'event_id': 'managed-snapshot-event', 'origin': 'manual',
                 'created_at': '2026-01-01T00:00:00Z', 'before_hash': None, 'before_path': None,
                 'after_hash': published['candidate_hash'], 'after_path': str(snapshot)}
        (snapshot / 'SKILL.md').write_text('tampered after publication\n', encoding='utf-8')
        plan = {'name': 'fixture-skill', 'target': str(self.live), 'latest': event,
                'start': event, 'events': ['managed-snapshot-event'], 'evidence': []}
        with learning.connection(config) as db:
            with self.assertRaisesRegex(ValueError, 'snapshot changed'):
                periodic._review_evidence(config, db, plan, {'name': 'fixture-skill'}, lambda: config)

    def strict_periodic_repair(self, case, *, reflect=True, expected='applied', pin=False):
        from scripts import learning_periodic_schedule, learning_problems
        from scripts.learning_observations import write_observation
        from tests.test_learning_basic import BasicPublicationTests

        self.enterContext(patch.object(learning, 'wake'))
        self.enterContext(patch.object(learning, 'register_enrollment'))
        self.policy['automation'].update(reflect=reflect, continuous_learning={'rollback_on_regression': False})
        self.enroll()
        apply = candidates.apply_candidate

        def manual(**kwargs):
            return apply(harness='codex', catalog_probe=BasicPublicationTests.native_probe, **kwargs)

        def scheduled_review():
            active = learning.config_for(self.project)
            with learning.connection(active) as db:
                batch = learning_periodic_schedule.prepare(db, active, force=True)
                db.commit()
                report = self.review(batch['id'])
                learning_periodic_schedule.mark_handled(db, batch['id'], active, report)
                db.commit()
                return report

        with patch.object(candidates, 'apply_candidate', side_effect=manual):
            self.publish('Use the word correct.')
            scheduled_review()
            before = self.publish('Use the word incorrect.')

        config = learning.config_for(self.project)

        def checked(session, kind, value):
            pair = ('codex', session, 'first')
            inventory = learning.source_inventory(config)
            version = tree_hash(self.live)
            latest = learning.staged_candidates(config['state'], limit=None, publication_times=True)[0]
            start = latest['publication_ms'][1] + 10
            learning.observe(self.project, *pair, 'user', 'Sort the selected names.', [], defer_feedback=True)
            learning.observe(self.project, *pair, 'assistant', 'A sorted report.', inventory,
                             capture_facts={'journal': {'client': 'codex_cli', 'reads': inventory,
                                                        'started_at_ms': start, 'finished_at_ms': start + 1}})
            with learning.connection(config) as db:
                proof = {'provenance': 'native', 'case_id': case, 'skill': 'fixture-skill',
                         'version': version, 'input_hash': value, 'artifacts': {'result': 'a' * 64},
                         'dataset_sha256': sha256((self.project / 'train.json').read_bytes()).hexdigest(),
                         'tool_event_hashes': ['1' * 64]}
                write_observation(db, *pair, 'example', kind, 'invoice', session, case_id=case,
                                  bindings={'fixture-skill': version}, excerpt='Checked output.',
                                  details={'proof': proof})
                db.commit()
                row, = learning_problems.status(db, config)['problems']
                return row

        current = checked('broken', 'failure', 'a' * 64)
        self.assertEqual(current['state'], 'confirmed')
        if pin:
            from scripts.learning_curator import dispatch

            dispatch('pin', root=self.project, skill=self.live.name,
                     source=self.live.relative_to(self.project).as_posix())
        result = scheduled_review()
        item, = result['items']
        self.assertEqual(item['status'], expected, item.get('reason'))
        if not pin:
            self.assertEqual(item['optimizer']['training_case_ids'], ['train'])
        return before, result, item, checked

    def test_strict_pin_precedes_any_reflect_queue_reason(self):
        before, report, _, _ = self.strict_periodic_repair('train', reflect=False, expected='pinned', pin=True)
        self.assertEqual(self.optimizer_calls, [])
        self.assertEqual(tree_hash(self.live), before['candidate_hash'])
        self.assertIn('problem_history', report)
        row, = report['problem_history']['overview']
        self.assertEqual(row['decision'], 'pinned')
        wait, = report['problem_history']['waiting']
        self.assertEqual((wait['kind'], wait['reason']), ('permission', 'pinned'))

    def test_strict_comparison_wait_is_independent_of_reflect(self):
        from scripts import learning_assessment, learning_curator

        evaluate = periodic._cached_evaluation

        def partial(config, name, current, previous, cases, evals, workspace, *args, **kwargs):
            result = evaluate(config, name, current, previous, cases, evals, workspace, *args, **kwargs)
            if workspace.name.startswith('verify-'):
                result['complete'] = False
            return result

        with patch.object(periodic, '_cached_evaluation', side_effect=partial):
            before, report, item, _ = self.strict_periodic_repair(
                'train', reflect=False, expected='incomplete_candidate')
        self.assertEqual(len(self.optimizer_calls), 1)
        self.assertEqual(tree_hash(self.live), before['candidate_hash'])
        self.assertIn('problem_history', report)
        row, = report['problem_history']['overview']
        self.assertEqual(row['candidate_id'], item['candidate_id'])
        wait, = report['problem_history']['waiting']
        self.assertEqual((wait['kind'], wait['reason']), ('ab', 'incomplete_comparison'))
        self.assertEqual(row['decision_source'], 'periodic')

        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            learning_curator.pin(root=self.project, skill=self.live.name,
                                 source=self.live.relative_to(self.project).as_posix())
            before_reads = db.total_changes
            history = learning_assessment.current_assessment(db, config)['problem_history']
            self.assertEqual(db.total_changes, before_reads)
        wait, = history['waiting']
        self.assertEqual((wait['kind'], wait['reason']), ('permission', 'pinned'))
        self.assertEqual(self.review(3)['items'][0]['status'], wait['reason'])
        self.assertEqual(len(self.optimizer_calls), 1)

    def test_independent_periodic_fix_does_not_claim_a_different_defect(self):
        _, report, entry, checked = self.strict_periodic_repair('invoice-lines')
        self.assertNotIn('problem', entry)
        self.assertFalse(report.get('repairs'))
        self.assertNotIn('repair', checked('invoice-exercise', 'success', 'b' * 64))

    def test_changed_artifact_requirement_under_the_same_id_needs_new_proof(self):
        from scripts import learning_problems

        _, _, _, checked = self.strict_periodic_repair('train')
        self.assertEqual(checked('exercise', 'success', 'b' * 64)['repair']['status'], 'observed')
        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            db.execute("UPDATE observations SET details=json_set(details,'$.case.checks',json(?)) "
                       "WHERE session='exercise' AND kind='success'", (json.dumps([{'type': 'exists'}]),))
            row, = learning_problems.status(db, config)['problems']
            self.assertEqual(row['repair']['status'], 'awaiting_use')

    def test_partial_artifact_metadata_cannot_replace_the_approved_check(self):
        from scripts import learning_problems

        _, _, _, checked = self.strict_periodic_repair('train')
        checked('exercise', 'success', 'b' * 64)
        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            db.execute("UPDATE observations SET details=json_set(details,'$.proof.artifacts.second',?) "
                       "WHERE session='exercise' AND kind='success'", ('b' * 64,))
            row, = learning_problems.status(db, config)['problems']
            self.assertEqual(row['repair']['status'], 'observed')
            db.execute("UPDATE observations SET details=json_remove(details,'$.proof.dataset_sha256')")
            row, = learning_problems.status(db, config)['problems']
            self.assertEqual(row['repair']['status'], 'awaiting_use')

    def test_an_artifact_failure_cannot_answer_a_separate_user_correction(self):
        from scripts import learning_problems

        _, _, _, checked = self.strict_periodic_repair('train')
        checked('exercise', 'success', 'b' * 64)
        key = ('codex', 'broken', 'later')
        learning.observe(self.project, *key, 'user', 'Fix the missing explanation in your answer.', [],
                         target_turn='first', defer_feedback=True)
        learning.observe(self.project, *key, 'assistant', 'I received the correction.', [],
                         capture_facts={'journal': {'client': 'codex_cli', 'reads': {}}})
        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            self.assertTrue(db.execute("SELECT 1 FROM outcome_events WHERE origin='feedback'").fetchone())
            row, = learning_problems.status(db, config)['problems']
            self.assertEqual(row['repair']['status'], 'awaiting_use')
            # Learning retains the observed correction even when reuse
            # measurement is paused and cannot supply its own event.
            db.execute("DELETE FROM outcome_events WHERE origin='feedback'")
            row, = learning_problems.status(db, config)['problems']
            self.assertEqual(row['repair']['status'], 'awaiting_use')

    def test_strict_periodic_repair_waits_for_an_independent_checked_use(self):
        before, result, item, checked = self.strict_periodic_repair('train')
        self.assertEqual(item['problem']['version'], before['candidate_hash'])
        self.assertEqual(len(self.optimizer_calls), 1)
        self.assertIn('repairs', result)
        self.assertEqual(len(result['repairs']), 1)
        self.assertEqual(result['repairs'][0]['status'], 'awaiting_use')
        row = checked('exercise', 'success', 'b' * 64)
        self.assertEqual(row['repair']['status'], 'observed')
        self.assertEqual(row['repair']['candidate_id'], item['candidate_id'])
        self.assertEqual(row['repair']['version'], tree_hash(self.live))
        self.assertEqual(len(self.optimizer_calls), 1)

    def test_audit_and_automatic_successor_with_approved_ab(self):
        prior = self.publish('Use the word correct.')
        self.assertEqual(self.review(1)['items'][0]['status'], 'audited')
        broken = self.publish('Use the word incorrect.')
        report = self.review(2)
        self.assertEqual(report['items'][0]['status'], 'applied', report['items'][0].get('reason'))
        self.assertEqual(self.review_evidence, [['Contains required literal for train']])
        review_usage = report['resources']['phases']['revision-review']
        self.assertEqual(review_usage['model_runs'], 1)
        self.assertEqual(review_usage['tokens']['total'], 31)
        self.assertEqual(self.quality_calls[1], (broken['candidate_hash'], prior['candidate_hash']))
        self.assertEqual(len(self.quality_calls), 3)
        self.assertEqual(len(self.optimizer_calls), 1)
        self.assertEqual(tree_hash(self.live), report['items'][0]['published_hash'])
        self.assertTrue(Path(report['report_html']).exists())
        self.assertEqual(self.review(2)['items'][0]['status'], 'applied')
        self.assertEqual(self.review(3)['status'], 'empty')
        self.assertEqual(len(self.quality_calls), 3)

    def test_reopen_only_spends_on_a_new_reproduced_training_problem(self):
        publication = self.publish('Use the word pending.')
        version = publication['candidate_hash']
        config = learning.config_for(self.project)

        self.optimize = self.no_change

        def record(turn, reason):
            with learning.connection(config) as db:
                learning.record(db, turn, 'fixture-skill', version, 'session', 'codex', 's', turn,
                                'family', 'train', 'failure', reason, reproducible=True)
                db.commit()

        record('bad', 'Missing the literal.')
        self.assertEqual(self.review(1)['items'][0]['status'], 'no_change')
        # A previous release tied this proposal to the evidence hash in its cohort.
        reviews = config['state'] / 'periodic-reviews'
        plan, = json.loads((reviews / '1/cohort.json').read_text())['plans']
        audit, = (reviews / 'artifacts').glob('*/codex.json')
        settings = config['skills'][self.live.name]
        old_key = periodic.fingerprint([audit.parent.name, {'train': 'Missing the literal.'},
                                        plan['evidence_hash'], None, settings.get('optimizer'), settings.get('editable')])
        self.assertTrue((reviews / 'artifacts' / old_key / 'proposal.json').is_file())
        with learning.connection(config) as db:
            columns = {row['name'] for row in db.execute('PRAGMA table_info(learning_periodic_seen)')}
            if 'optimizer_basis' in columns:
                db.execute('ALTER TABLE learning_periodic_seen DROP COLUMN optimizer_basis')
            db.commit()
        # A new observation can change the live estimate without changing the draft.
        record('repeat', 'Missing the literal.')
        self.review(2)
        record('again', 'Missing the literal.')
        self.review(3)
        self.assertEqual((len(self.quality_calls), len(self.optimizer_calls)), (1, 1))
        record('new', 'The literal was printed in the wrong file.')
        self.assertEqual(self.review(4)['items'][0]['status'], 'no_change')
        self.assertEqual((len(self.quality_calls), len(self.optimizer_calls)), (1, 2))
        self.assertIn('wrong file', self.optimizer_calls[-1])

    def _record_correction(self, config, *, profile=None):
        from scripts.learning_observations import save_feedback

        harness = 'hermes' if profile else 'codex'
        with patch.object(learning, 'wake'):
            for turn, role, content in [('task', 'user', 'Write an output.'), ('task', 'assistant', 'Output recorded.'),
                                        ('reply', 'user', 'Fixture follow-up.'), ('reply', 'assistant', 'Acknowledged.')]:
                loaded = learning.source_inventory(config, hermes=bool(profile)) if (turn, role) == ('task', 'assistant') else []
                learning.observe(self.project, harness, 's', turn, role, content, loaded, hermes_home=profile)
        with learning.connection(config) as db:
            text = 'Use the required literal instead. [skillcraft-case:train]'
            self.assertTrue(learning.record_feedback(db, harness, 's', 'reply', 'task', text, kind='correction'))
            save_feedback(db, harness, 's', 'reply', 'task', text, 'correction')
            db.commit()

    def test_consumed_session_correction_does_not_return_as_an_observation(self):
        version = self.publish('Use the word pending.')['candidate_hash']
        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            learning.record(db, 'prior', self.live.name, version, 'ab', 'codex', 's', 'task',
                            'family', 'train', 'failure', 'Missing the literal.', True)
            db.commit()
        self._record_correction(config)
        with learning.connection(config) as db:
            db.execute('UPDATE evidence SET consumed=1')
            db.commit()
        self.assertEqual(self.review(1)['items'][0]['status'], 'audited')
        self.assertEqual(self.optimizer_calls, [])

    def test_consumed_imported_hermes_correction_does_not_reopen_improve(self):
        version = self.publish('Use the word pending.')['candidate_hash']
        profile = self.home / 'hermes'
        profile.mkdir()
        self.assertEqual(learning.main(['--hermes-home', str(profile), 'enable', str(self.project), '--auto-import']), 0)
        config = learning.config_for(self.project)
        self._record_correction(learning.config_for(self.project, hermes_home=profile), profile=profile)
        with learning.connection(config) as db:
            learning.record(db, 'prior', self.live.name, version, 'ab', 'codex', 's', 'task',
                            'family', 'train', 'failure', 'Missing the literal.', True)
            db.commit()
        with patch.object(learning, 'wake'):
            imported = learning.import_hermes(self.project, profile)
        self.assertEqual((imported['imported'], imported['observations']), (1, 1))
        with learning.connection(config) as db:
            db.execute('UPDATE evidence SET consumed=1')
            db.commit()
        self.assertEqual(self.review(1)['items'][0]['status'], 'audited')
        self.assertEqual(self.optimizer_calls, [])

    def test_imported_receipt_does_not_hide_a_different_retained_correction(self):
        from scripts.learning_observations import write_observation

        version = self.publish('Use the word pending.')['candidate_hash']
        config = learning.config_for(self.project)
        native = ['hermes', 's', 'reply', 'task', self.live.name, 'correction']
        identity = sha256(json.dumps(native, separators=(',', ':')).encode()).hexdigest()
        with learning.connection(config) as db:
            learning.record(db, 'hermes-import:' + identity, self.live.name, version, 'session', 'hermes', 's',
                            'task', 'family', 'train', 'correction', 'Use the first literal.', True)
            db.execute("UPDATE evidence SET consumed=1")
            # A different profile can have the same native IDs, with different retained feedback.
            write_observation(db, 'hermes', 's', 'task', 'reply', 'correction', self.live.name, 'family',
                              bindings={self.live.name: version}, case_id='train', excerpt='Use the second literal.',
                              details={'prompt': 'Write an output.', 'answer': 'Done.', 'review_turn': 'reply'})
            db.commit()
        self.optimize = self.no_change
        self.assertEqual(self.review(1)['items'][0]['status'], 'no_change')
        self.assertIn('Use the second literal.', self.optimizer_calls[0])
        self.assertNotIn('Use the first literal.', self.optimizer_calls[0])

    def test_truncated_hermes_correction_cannot_prove_an_imported_receipt_matches(self):
        from scripts.learning_observations import LEGACY_EXCERPT_LIMIT

        prefix = 'x' * LEGACY_EXCERPT_LIMIT
        self._check_distinct_corrections(prefix, prefix + ' first.')

    def test_imported_correction_is_not_equal_to_the_prefix_before_a_null_character(self):
        self._check_distinct_corrections('Keep the literal.', 'Keep the literal.\x00 Additional correction.')

    def _check_distinct_corrections(self, prefix, note):
        from scripts.learning_observations import write_observation

        version = self.publish('Use the word pending.')['candidate_hash']
        config = learning.config_for(self.project)
        native = ['hermes', 's', 'reply', 'task', self.live.name, 'correction']
        identity = sha256(json.dumps(native, separators=(',', ':')).encode()).hexdigest()
        with learning.connection(config) as db:
            learning.record(db, 'hermes-import:' + identity, self.live.name, version, 'session', 'hermes', 's',
                            'task', 'family', 'train', 'correction', note)
            write_observation(db, 'hermes', 's', 'task', 'reply', 'correction', self.live.name, 'family',
                              bindings={self.live.name: version}, case_id='train', excerpt=prefix,
                              details={'prompt': 'Write an output.', 'answer': 'Done.', 'review_turn': 'reply'})
            db.execute("UPDATE evidence SET consumed=1")
            self.assertEqual(len(periodic._evidence(db, config, self.live.name, version)), 1)
            db.execute("UPDATE evidence SET consumed=0")
            db.commit()
        self.optimize = self.no_change
        self.assertEqual(self.review(1)['items'][0]['status'], 'no_change')
        with learning.connection(config) as db:
            self.assertEqual(db.execute("SELECT consumed FROM evidence WHERE origin='session'").fetchone()[0], 0)

    def test_periodic_consumes_only_the_original_correction_when_reproduction_came_later(self):
        from scripts import learning_worker

        version = self.publish('Use the word pending.')['candidate_hash']
        self.policy['skills'] = {self.live.name: {'train': 'train.json', 'holdout': 'holdout.json'}}
        self.enroll()
        config = learning.config_for(self.project)
        self._record_correction(config)
        with learning.connection(config) as db:
            self.assertEqual(db.execute("SELECT reproducible FROM evidence WHERE kind='correction'").fetchone()[0], 0)
        self.optimize = self.no_change
        self.assertEqual(self.review(1)['items'][0]['status'], 'no_change')
        with learning.connection(config) as db:
            learning.record(db, 'later', self.live.name, version, 'ab', 'codex', 's', 'later',
                            'new-family', 'train', 'failure', 'A different problem.', True)
            learning.queue(db, 'later')
            db.commit()
        with patch.object(learning_worker, 'run_model', side_effect=self.no_change):
            learning_worker.work(config)
        self.assertEqual(len(self.optimizer_calls), 2)
        self.assertIn('A different problem.', self.optimizer_calls[-1])
        self.assertNotIn('Use the required literal instead.', self.optimizer_calls[-1])

    def test_periodic_use_of_observation_only_does_not_consume_a_later_correction(self):
        from scripts.learning_observations import write_observation

        version = self.publish('Use the word pending.')['candidate_hash']
        config = learning.config_for(self.project)

        def correction(db, turn):
            write_observation(db, 'codex', 's', 'task', turn, 'correction', self.live.name, 'family',
                              bindings={self.live.name: version}, case_id='train', excerpt=f'Fix the literal in {turn}.',
                              details={'prompt': 'Write an output.', 'answer': 'Done.', 'review_turn': turn})
            db.commit()

        self.optimize = self.no_change
        with learning.connection(config) as db:
            correction(db, 'first')
        self.assertEqual(self.review(1)['items'][0]['status'], 'no_change')
        with learning.connection(config) as db:
            correction(db, 'second')
            fresh = periodic._evidence(db, config, self.live.name, version)
            self.assertEqual([row['note'] for row in fresh], ['Fix the literal in second.'])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE kind='correction'").fetchone()[0], 2)
        self.review(2)
        self.assertEqual(len(self.optimizer_calls), 2)
        self.assertIn('second', self.optimizer_calls[-1])

    def _pause_before_improve(self):
        from scripts import learning_dispatch

        version = self.publish('Use the word pending.')['candidate_hash']
        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            learning.record(db, 'first', self.live.name, version, 'session', 'codex', 's', 't',
                            'family', 'train', 'failure', 'Detail from original turn.', True)
            db.commit()
        with patch.object(periodic, '_review_item', side_effect=learning_dispatch.Deferred('opencode_unavailable')):
            self.assertEqual(self.review(1)['status'], 'opencode_unavailable')
        return config

    def test_resumed_improve_skips_evidence_already_handled_by_scheduled_learning(self):
        config = self._pause_before_improve()
        with learning.connection(config) as db:
            db.execute("UPDATE evidence SET consumed=1 WHERE witness='first'")
            db.commit()
        self.assertEqual(self.review(1)['items'][0]['status'], 'audited')
        self.assertEqual(self.optimizer_calls, [])

    def test_resumed_improve_rechecks_late_holdout_relations(self):
        from scripts.learning_observations import write_observation

        config = self._pause_before_improve()
        with learning.connection(config) as db:
            write_observation(db, 'codex', 's', 't', 'later', 'success', self.live.name, 'family',
                              details={'proof': {'provenance': 'native', 'input_rows_sha256': ['protected-row']}})
            db.commit()
        with patch('scripts.learning_experience.protected_row_hashes', return_value={'protected-row'}):
            self.assertEqual(self.review(1)['items'][0]['status'], 'audited')
        self.assertEqual(self.optimizer_calls, [])

    def test_consumed_case_does_not_spend_twice_via_a_parallel_artifact_receipt(self):
        from scripts.learning_observations import write_observation

        publication = self.publish('Use the word pending.')
        version = publication['candidate_hash']
        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            learning.record(db, 'artifact:codex:s:bad:digest:failure', 'fixture-skill', version, 'tool_check', 'codex', 's', 'bad',
                            'family', 'train', 'failure', 'Missing literal.', reproducible=True)
            db.execute("UPDATE evidence SET consumed=1 WHERE origin='tool_check'")
            write_observation(db, 'codex', 's', 'bad', 'digest:failure', 'failure', 'fixture-skill', 'family',
                              bindings={'fixture-skill': version}, case_id='train')
            db.commit()
        with patch('scripts.learning_reflection._evidence', return_value=True):
            self.assertEqual(self.review(1)['items'][0]['status'], 'audited')
            self.assertEqual(self.optimizer_calls, [])
            with learning.connection(config) as db:
                # Another artifact on the same turn is still eligible for follow-up.
                write_observation(db, 'codex', 's', 'bad', 'other:failure', 'failure', 'fixture-skill', 'family',
                                  bindings={'fixture-skill': version}, case_id='train')
                db.commit()
            self.review(2)
        self.assertEqual(len(self.optimizer_calls), 1)

    def test_consumed_mirrored_check_does_not_silence_another_profile(self):
        version = self.publish('Use the word pending.')['candidate_hash']
        config = learning.config_for(self.project)
        with learning.connection(config) as db, patch('scripts.learning_reflection._evidence', return_value=True):
            for profile in ('first', 'second'):
                witness = json.dumps(['hermes', 's', 't', 'proof:failure', 'failure', profile], separators=(',', ':'))
                db.execute("""INSERT INTO observations
                    (witness,harness,session,turn,kind,topic,skill,version,independent,case_id,excerpt,details)
                    VALUES (?,'hermes','s','t','failure','fixture-skill','fixture-skill',?,'family','train',?,?)""",
                           (witness, version, profile, json.dumps({'hermes_profile': profile})))
                if profile == 'first':
                    learning.record(db, 'hermes-tool-check:' + witness, 'fixture-skill', version, 'tool_check',
                                    'hermes', 's', 't', 'family', 'train', 'failure', 'No literal.', True)
                    db.execute("UPDATE evidence SET consumed=1 WHERE origin='tool_check'")
            db.commit()
        with patch('scripts.learning_reflection._evidence', return_value=True):
            self.review(1)
        prompt, = self.optimizer_calls
        training, = json.loads(prompt.split('\n', 1)[1])['training_checks']
        self.assertEqual(training['evidence'], 'second')

    def test_periodic_first_finishes_only_the_artifact_actually_used(self):
        from scripts.learning_observations import write_observation

        version = self.publish('Use the word pending.')['candidate_hash']
        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            for case in ('train', 'holdout'):
                event = case + ':failure'
                learning.record(db, 'artifact:codex:s:t:' + event, 'fixture-skill', version, 'tool_check',
                                'codex', 's', 't', 'family', case, 'failure', 'Missing literal.', True)
                write_observation(db, 'codex', 's', 't', event, 'failure', 'fixture-skill', 'family',
                                  bindings={'fixture-skill': version}, case_id=case)
            db.commit()

        self.optimize = self.no_change
        with patch('scripts.learning_reflection._evidence', return_value=True):
            self.assertEqual(self.review(1)['items'][0]['status'], 'no_change')
        with learning.connection(config) as db:
            self.assertEqual(dict(db.execute("SELECT case_id,consumed FROM evidence")), {'train': 1, 'holdout': 0})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observations WHERE skill='fixture-skill'").fetchone()[0], 2)

    def test_periodic_optimizer_omits_holdout_copies_in_frozen_skill(self):
        references = self.home / 'proposal' / 'references'
        references.mkdir(parents=True)
        protected = '{"schedule":["SC_PERIODIC_HELDOUT_ALPHA","SC_PERIODIC_HELDOUT_ALPHA","SC_PERIODIC_HELDOUT_BETA"]}'
        (references / 'copy.md').write_text(protected)
        (references / 'reformatted.txt').write_text(
            '{"rows": ["SC_PERIODIC_HELDOUT_BETA", "SC_PERIODIC_HELDOUT_ALPHA", "SC_PERIODIC_HELDOUT_ALPHA"]}')
        (references / 'public.md').write_text('Keep the ordinary Periodic notes.')
        (self.project / 'fixture.json').write_text(protected)
        heldout = json.loads((self.project / 'holdout.json').read_bytes())
        case = heldout['evals'][0]
        case['files'] = ['fixture.json']
        case['checks'].append({'type': 'json_multiset_matches_input', 'text': 'Protect the scheduled rows.',
                               'file': 'report.json', 'input': {'file': 'fixture.json', 'path': ['schedule']}})
        self.policy['defaults']['editable'] = ['SKILL.md', 'references/*']
        write_json(self.project / 'holdout.json', heldout)
        self.enroll()
        self.publish('Use the word correct.')
        self.assertEqual(self.review(1)['items'][0]['status'], 'audited')
        self.publish('Use the word incorrect.')
        report = self.review(2)
        self.assertEqual(report['items'][0]['status'], 'applied', report['items'][0].get('reason'))
        prompt, = self.optimizer_calls
        self.assertIn('Keep the ordinary Periodic notes.', prompt)
        self.assertNotIn('SC_PERIODIC_HELDOUT_ALPHA', prompt)
        self.assertNotIn('references/copy.md', prompt)
        self.assertNotIn('references/reformatted.txt', prompt)

    def test_no_ab_audit_and_after_publish_do_not_compare_even_with_approved_cases(self):
        self.policy['automation']['ab_before_apply'] = False
        self.policy['automation']['periodic_review']['mode'] = 'audit'
        self.enroll()
        prior = self.publish('Use the word correct.')
        with patch.object(periodic, 'evaluate_static', side_effect=AssertionError('static A/B ran')):
            item, = self.review(1)['items']
            self.assertEqual('reviewed_evidence', item['status'])
            self.assertEqual(0, item['ab_calls'])
            self.assertEqual(prior['candidate_hash'], item['active_hash'])
            self.policy['automation']['periodic_review']['mode'] = 'improve'
            self.enroll()
            published = self.publish_with_script('Use the word incorrect.', 'printf incorrect')
            item, = self.review(2)['items']
            self.assertEqual(published['candidate_hash'], item['active_hash'])
            self.assertEqual('reviewed_evidence', item['status'])
            self.assertEqual(0, item['ab_calls'])
        self.assertEqual([], self.quality_calls)
        self.assertEqual([], self.optimizer_calls)
        self.assertEqual([], self.review_evidence)
        self.assertEqual(published['candidate_hash'], tree_hash(self.live))

    def test_denying_publication_keeps_script_comparison_text_only(self):
        self.policy['automation']['permissions'] = {'publication': False, 'comparison': True}
        self.enroll()
        self.publish_with_script('Use the word correct.', 'printf correct')
        before = tree_hash(self.live)
        with patch.object(periodic, 'evaluate_static', side_effect=ValueError('stop at static evaluator')) as audit:
            self.review(1)
        audit.assert_called_once()
        self.assertEqual([], self.quality_calls)
        self.assertEqual(before, tree_hash(self.live))

    def test_manual_skill_with_publication_disabled_still_gets_an_evidence_report(self):
        self.skill(self.live, 'Use the word correct.')
        self.policy['automation'].update(ab_before_apply=False, reflect=True)
        self.policy['skills'] = {'fixture-skill': {'source': self.live.relative_to(self.project).as_posix(),
                                                 'auto_apply': False}}
        self.enroll()
        version = tree_hash(self.live)
        item, = self.review(1)['items']
        self.assertEqual('reviewed_evidence', item['status'])
        self.assertEqual(0, item['reflect_queue']['enqueued'])
        self.assertEqual(0, item['ab_calls'])
        self.assertEqual(version, tree_hash(self.live))

    def test_manual_existing_reviews_and_queues_without_cases_or_publications(self):
        self.policy['automation']['ab_before_apply'] = False
        self.policy['automation']['reflect'] = True
        self.policy['automation'].pop('cases')
        self.policy['automation'].pop('harnesses')
        self.enroll()
        self.skill(self.live, 'Use the word correct.')
        config = learning.config_for(self.project)
        version = tree_hash(self.live)
        with learning.connection(config) as db:
            details = json.dumps({'prompt': 'Prepare the independent fixture report.', 'review_turn': 'feedback',
                                  'answer': 'Preserve the expected rule.'})
            for witness, active_version in [('current', version), ('previous', 'old-hash')]:
                db.execute(
                    'INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,'
                    'independent,excerpt,details) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    (witness, 'codex', witness, 'final', 'correction', 'fixture-topic', 'fixture-skill',
                     active_version, witness, 'Always preserve the verified rule for this task.', details),
                )
            item, = periodic.run_review(config, db, 1)['items']
            self.assertEqual(version, item['active_hash'])
            self.assertEqual([], item['publications'])
            self.assertEqual([], periodic.list_pending_publications(config['state']))
            self.assertEqual(0, item['ab_calls'])
            self.assertEqual(1, item['reflect_queue']['enqueued'])
            source, = db.execute('SELECT source_session FROM after_turn_queue').fetchone()
            self.assertEqual('current', source)
            self.assertEqual('empty', periodic.run_review(config, db, 2)['status'])
            db.execute(
                'INSERT INTO observations(witness,harness,session,turn,kind,topic,skill,version,'
                'independent,excerpt,details) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                ('new', 'opencode', 'new', 'final', 'correction', 'fixture-topic', 'fixture-skill',
                 version, 'new', 'Always check that every requested row is present before replying.', details),
            )
            later, = periodic.run_review(config, db, 3)['items']
            self.assertEqual(1, later['reflect_queue']['enqueued'])
            self.assertEqual(1, later['reflect_queue']['duplicates'])
            self.assertEqual('empty', periodic.run_review(config, db, 4)['status'])

    def test_existing_rotation_after_edit_then_opt_out(self):
        self.policy['automation']['ab_before_apply'] = False
        self.policy['automation']['periodic_review']['max_skills_per_batch'] = 1
        self.enroll()
        self.skill(self.live, 'Use the word correct.')
        other = self.live.with_name('other-skill')
        self.skill(other, 'Report the count.')
        metadata = other / 'SKILL.md'
        metadata.write_text(metadata.read_text().replace('name: fixture-skill', 'name: other-skill'))
        first, = self.review(1)['items']
        self.assertEqual('fixture-skill', first['name'])
        self.skill(self.live, 'Owner changed the instructions.')
        second, = self.review(2)['items']
        self.assertEqual('other-skill', second['name'])
        third, = self.review(3)['items']
        self.assertEqual(tree_hash(self.live), third['active_hash'])
        self.assertNotEqual(first['active_hash'], third['active_hash'])
        self.policy['automation']['periodic_review']['include_existing'] = False
        self.enroll()
        self.skill(self.live, 'Owner changed the instructions again.')
        self.assertEqual('empty', self.review(4)['status'])
        published = self.publish('Keep the documented rule.')
        item, = self.review(5)['items']
        self.assertEqual(published['candidate_hash'], item['active_hash'])
        self.assertEqual('published_evidence', item['review_kind'])
        self.assertEqual([], self.quality_calls)

    def test_frozen_existing_plan_rejects_an_owner_edit_and_later_reviews_current_version(self):
        self.policy['automation']['ab_before_apply'] = False
        self.enroll()
        self.skill(self.live, 'Use the word correct.')
        with patch.object(periodic, '_review_evidence', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.review(1)
        self.skill(self.live, 'The owner updated the rule.')
        blocked, = self.review(1)['items']
        self.assertEqual('blocked', blocked['status'])
        self.assertIn('Active skill changed', blocked['reason'])
        item, = self.review(2)['items']
        self.assertEqual(tree_hash(self.live), item['active_hash'])
        self.assertEqual('reviewed_evidence', item['status'])

    def enable_description(self, *, include_existing):
        self.policy['automation']['reflect'] = True
        self.policy['automation']['continuous_learning'] = {'optimize_description': True}
        self.policy['automation']['periodic_review']['include_existing'] = include_existing
        self.skill(self.live, 'Keep the documented rule.')
        for part in ('train', 'holdout'):
            fixture = self.project / f'{part}.json'
            data = json.loads(fixture.read_bytes())
            data['evals'][0]['trigger_negatives'] = [f'Translate the separate {part} fixture.']
            write_json(fixture, data)
        self.enroll()

    def add_existing_skill(self, name='another-skill'):
        other = self.skill(self.live.with_name(name), 'Review each total.') / 'SKILL.md'
        other.write_text(other.read_text().replace('name: fixture-skill', f'name: {name}'))
        return other.parent

    def test_publication_and_description_rotate_without_repeating_a_finished_review(self):
        automation = self.policy['automation']
        automation['periodic_review']['max_skills_per_batch'] = 1
        automation['cases']['another-skill'] = dict(automation['cases']['fixture-skill'])
        self.enable_description(include_existing=True)
        self.publish('Use the word correct.')
        other = self.add_existing_skill()

        def no_miss(config, db, plan, entry, *args):
            self.assertEqual(plan['description']['target'], str(other))
            entry['status'] = 'selection_no_repeated_miss'
            return False

        with patch('scripts.learning_description.review', side_effect=no_miss) as probe:
            first, = self.review(1)['items']
            self.assertEqual((first['name'], first['status']), (self.live.name, 'audited'))
            self.review(1)
            self.assertEqual(len(self.quality_calls), 1)
            second, = self.review(2)['items']
            self.assertEqual((second['name'], second['status']), (other.name, 'selection_no_repeated_miss'))
            self.review(2)
            probe.assert_called_once()

    def test_publication_without_cases_and_existing_evidence_share_a_review(self):
        self.policy['automation']['cases'] = {}
        self.enroll()
        self.publish('Use the word correct.')
        other = self.add_existing_skill()
        config = learning.config_for(self.project)
        policy = config['automation']['periodic_review']
        with learning.connection(config) as db:
            periodic._ensure_review_state(db)
            published, existing = periodic._plans(config, db, policy)
            self.assertEqual(published['name'], self.live.name)
            self.assertTrue(published['events'])
            self.assertEqual(existing['name'], other.name)
            self.assertTrue(existing['evidence_review'])
            periodic._record_target(db, str(self.live), 'visit', 1)
            next_plan, = periodic._plans(config, db, {**policy, 'max_skills_per_batch': 1})
            self.assertEqual(next_plan['name'], other.name)
            periodic._record_target(db, str(other), 'visit', 1)
            self.assertEqual(periodic._plans(config, db, policy), [published, existing])

    def test_tied_publications_keep_chronological_order_ahead_of_undated_work(self):
        self.policy['automation']['cases'] = {}
        self.enroll()
        self.publish('Use the word correct.')
        other = self.add_existing_skill()
        third = self.add_existing_skill('z-skill')
        config = learning.config_for(self.project)
        groups = periodic.list_pending_publications(config['state'])
        event = groups[0]['events'][0]
        earlier = {**event, 'event_id': 'earlier', 'name': third.name,
                   'after_hash': tree_hash(third), 'created_at': event['created_at'] - 1}
        groups.append({'target': str(third), 'events': [earlier]})
        with learning.connection(config) as db, patch.object(periodic, 'list_pending_publications', return_value=groups):
            periodic._ensure_review_state(db)
            plans = periodic._plans(config, db, config['automation']['periodic_review'])
            self.assertEqual([p['name'] for p in plans], [third.name, self.live.name, other.name])

    def test_partial_description_review_does_not_repeat_the_first_probe(self):
        from scripts import learning_dispatch

        self.enable_description(include_existing=True)

        def disconnected(config, db, plan, entry, directory, *args):
            folder = directory / 'selection-fixture/before/train'
            learning_dispatch.start_preparation(folder, 'b' * 32)
            (folder / 'request.pending.json').replace(folder / 'request.json')
            raise learning_dispatch.Deferred('opencode_unavailable')

        with patch('scripts.learning_description.review', side_effect=disconnected) as review:
            report = self.review(1)
            self.assertEqual('awaiting_checks', report['items'][0]['status'])
            self.review(1)
            self.review(2)
            review.assert_called_once()

    def test_include_existing_false_skips_strict_description_for_manual_skill(self):
        from scripts.learning_description import opportunities

        self.enable_description(include_existing=False)

        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            self.assertIn('fixture-skill', opportunities(config, db, {}))
        with patch('scripts.learning_description.review', side_effect=AssertionError('description A/B ran')):
            self.assertEqual('empty', self.review(1)['status'])

    def test_home_reviews_manual_skill_under_home_policy(self):
        live = self.home / '.agents' / 'skills' / 'fixture-skill'
        self.skill(live, 'Use the word correct.')
        write_json(self.home / learning.CONFIG, {
            'schema_version': 1, 'enabled': True, 'scope': 'home', 'selection': 'all',
            'automation': {'improve': True, 'reflect': True, 'ab_before_apply': False,
                           'periodic_review': {'mode': 'improve'}},
        })
        self.assertEqual(learning.main(['enable', str(self.home)]), 0)
        config = learning.config_for(self.home)
        self.assertEqual('home', config['scope'])
        with learning.connection(config) as db:
            item, = periodic.run_review(config, db, 1)['items']
            self.assertEqual(str(live), item['target'])
            self.assertEqual('reviewed_evidence', item['status'])
            self.assertEqual([], item['publications'])

    def test_strict_periodic_script_revision_uses_static_audit_and_pre_apply_ab(self):
        self.policy['automation']['ab_before_apply'] = True
        self.policy['skills'] = {'fixture-skill': {'editable': ['scripts/*.sh']}}
        fixture_path = self.project / 'holdout-fixture.txt'
        fixture_path.write_text('approved holdout fixture\n', encoding='utf-8')
        for scenario in ('train', 'holdout'):
            path = self.project / f'{scenario}.json'
            data = json.loads(path.read_text(encoding='utf-8'))
            data['evals'][0]['expectations'] = [check['text'] for check in data['evals'][0]['checks']]
            if scenario == 'holdout':
                data['evals'][0]['files'] = [{'source': str(fixture_path), 'destination': 'notes.md'}]
            if scenario == 'holdout':
                data['evals'].append({
                    'id': 'explicit-protected', 'prompt': 'Keep the separately protected output.',
                    'expectations': ['Contains explicit protected literal'], 'protect': True,
                    'checks': [{'type': 'contains', 'text': 'Contains explicit protected literal',
                                'file': '_response.txt', 'value': 'correct'}],
                })
            write_json(path, data)
        self.enroll()
        self.publish_with_script('Use the word correct.', 'printf correct\\n\n')

        static_calls = []

        def static_pair(_config, _name, versions, cases, output, harness, models, *, repeats, timeout,
                        fixture_base, before_model=None, expected_fixture_hashes=None):
            from hashlib import sha256

            expected, = [hashes['notes.md'] for hashes in expected_fixture_hashes.values() if 'notes.md' in hashes]
            self.assertEqual(expected, sha256(fixture_path.read_bytes()).hexdigest())
            static_calls.append((versions, cases, output, fixture_base, before_model))
            active = (versions['with_skill'] / 'SKILL.md').read_text(encoding='utf-8')
            comparisons = {}
            for label, baseline_path in versions.items():
                if label == 'with_skill':
                    continue
                baseline = baseline_path / 'SKILL.md' if baseline_path else None
                old = baseline.read_text(encoding='utf-8') if baseline else ''
                comparisons[label] = {
                    'paired': len(cases) * repeats, 'expected': len(cases) * repeats,
                    'checks': [{'case_id': case['id'], 'check': case['checks'][0]['text'],
                                'baseline_passes': repeats if 'Use the word correct' in old else 0,
                                'active_passes': repeats if 'Use the word correct' in active else 0,
                                'deterministic': True, 'protected': bool(case.get('protect'))}
                               for case in cases],
                }
            output.mkdir(parents=True, exist_ok=True)
            write_json(output / 'benchmark.json', {'complete': True})
            report_path = output / 'report.json'
            write_json(report_path, {'complete': True, 'comparisons': comparisons})
            return {'harness': harness, 'model': models['model'], 'complete': True, 'html': None,
                    'report': str(report_path), 'report_hash': 'static-report',
                    'comparisons': comparisons,
                    'resources': {'model_runs': 1, 'tokens': {'total': 1}}}

        with patch('scripts.learning_script_ab.evaluate_static_pair', side_effect=static_pair):
            first = self.review(1)['items'][0]
        self.assertEqual('audited', first['status'], (first.get('reason'), first.get('audit')))
        broken = self.publish_with_script('Use the word incorrect.', 'printf incorrect\\n\n')
        holdout = json.loads((self.project / 'holdout.json').read_text(encoding='utf-8'))['evals'][0]
        from scripts.learning_observations import save_protected_cases
        with learning.connection(learning.config_for(self.project)) as db:
            save_protected_cases(db, 'fixture-skill', broken['candidate_hash'], [{
                'id': holdout['id'], 'group': 'inherited-holdout', 'prompt': holdout['prompt'],
                'expectations': holdout['expectations'], 'checks': holdout['checks'],
                'files': [{'source': str(fixture_path), 'destination': 'notes.md', 'role': 'fixture'}],
                'session_fixture_hashes': {'notes.md': digest(fixture_path)}, 'protect': True,
            }])
            db.commit()

        def optimize(_prompt, output, *_args, **_kwargs):
            write_json(output / 'response.txt', {'rationale': 'Correct the script.', 'changes': [
                {'path': 'scripts/check.sh', 'content': 'printf correct\\n\n'},
            ]})
            return {'status': 'completed'}

        def publish(_config, candidate, _settings, **kwargs):
            inputs = kwargs['ab_inputs']
            self.assertEqual({'train', 'holdout'}, set(inputs) - {
                'fixture_base', 'protected', 'before_model', 'fixture_hashes'})
            self.assertEqual(digest(fixture_path), inputs['fixture_hashes']['holdout']['notes.md'])
            self.assertEqual({'train'}, {row['id'] for row in inputs['train']})
            self.assertEqual({'holdout', 'explicit-protected'}, {row['id'] for row in inputs['holdout']})
            self.assertEqual({'holdout', 'explicit-protected'}, inputs['protected'])
            self.assertTrue(Path(inputs['fixture_base']).is_dir())
            self.assertTrue(callable(inputs['before_model']))
            recovered_holdout_files.clear()
            recovered_holdout_files.extend(
                (case['id'], case.get('files', [])) for case in inputs['holdout']
                if case['id'] in {'holdout', 'explicit-protected'}
            )
            inputs['before_model']()
            with kwargs['promotion_guard']():
                pass
            target = Path(candidate['target_path'])
            if not target.is_dir() or tree_hash(target) != candidate['candidate_hash']:
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(candidate['candidate_path'], target)
            candidate['status'] = 'applied_checked'
            write_json(Path(candidate['candidate_path']).parent / 'candidate.json', candidate)
            record = candidates.load_candidate(candidate_id=candidate['id'], state_dir=_config['state'])[0]
            ab_report = Path(_config['state']) / 'unused.json'
            write_json(ab_report, {'comparisons': {'codex': {
                'paired': 2, 'expected': 2, 'checks': [
                    {'case_id': 'holdout', 'check': 'literal', 'baseline_passes': 0, 'active_passes': 1},
                ],
            }}})
            record['script_ab'] = {'status': 'passed', 'report': str(ab_report),
                                   'report_hash': 'unused'}
            # The periodic report retains the candidate comparison summary separately.
            candidates._save_candidate(_config['state'], record['id'], record, record['record_revision'])
            if should_interrupt[0]:
                should_interrupt[0] = False
                raise KeyboardInterrupt
            return {'status': 'applied_checked', 'code_verification': 'static_review'}

        should_interrupt = [True]
        recovered_holdout_files = []
        with (patch('scripts.learning_script_ab.evaluate_static_pair', side_effect=static_pair),
              patch.object(self, 'optimize', side_effect=optimize) as model,
              patch('scripts.learning_script_apply.publish_script_draft', side_effect=publish) as script_apply):
            with self.assertRaises(KeyboardInterrupt):
                self.review(2)
            config = learning.config_for(self.project)
            item_dir = config['state'] / 'periodic-reviews' / '2' / sha256(str(self.live).encode()).hexdigest()[:16]
            pending = json.loads((item_dir / 'activation-intent.json').read_text(encoding='utf-8'))
            self.assertFalse(pending['passed_ab'])
            self.assertEqual(['holdout', 'explicit-protected'],
                             [case['id'] for case in pending['protected_cases']])
            inherited = next(case for case in pending['protected_cases'] if case['id'] == 'holdout')
            self.assertEqual(digest(fixture_path), inherited['session_fixture_hashes']['notes.md'])
            self.assertTrue(Path(inherited['files'][0]['source']).is_file())
            with learning.connection(config) as db:
                self.assertEqual(0, db.execute(
                    'SELECT COUNT(*) FROM protected_session_cases WHERE skill=? AND version=?',
                    ('fixture-skill', tree_hash(self.live)),
                ).fetchone()[0])
            report = self.review(2)
        item = report['items'][0]
        self.assertEqual('applied', item['status'], item.get('reason'))
        self.assertGreaterEqual(len(static_calls), 2, 'Both published script snapshots must use text-only audit')
        self.assertIsNone(static_calls[0][0]['without_skill'])
        self.assertIn('previous_skill', static_calls[1][0])
        self.assertEqual(0, len(self.quality_calls), 'Strict script audits must not mount the skill natively')
        self.assertIs(model.call_args.kwargs['text_only'], True)
        self.assertIsNotNone(script_apply.call_args.kwargs['ab_inputs'])
        self.assertIn('script_ab', item)
        self.assertEqual({'holdout', 'explicit-protected'}, script_apply.call_args.kwargs['ab_inputs']['protected'])
        config = learning.config_for(self.project)
        item_dir = config['state'] / 'periodic-reviews' / '2' / sha256(str(self.live).encode()).hexdigest()[:16]
        intent = json.loads((item_dir / 'activation-intent.json').read_text(encoding='utf-8'))
        self.assertTrue(intent['passed_ab'])
        self.assertEqual(['holdout', 'explicit-protected'], [case['id'] for case in intent['protected_cases']])
        rebound = next(files for case_id, files in recovered_holdout_files if case_id == 'holdout')
        inherited = next(case for case in intent['protected_cases'] if case['id'] == 'holdout')
        self.assertEqual(rebound[0]['source'], inherited['files'][0]['source'])
        self.assertEqual(digest(fixture_path), digest(Path(inherited['files'][0]['source'])))
        with learning.connection(config) as db:
            saved = db.execute('SELECT payload FROM protected_session_cases WHERE skill=? AND version=?',
                               ('fixture-skill', item['published_hash'])).fetchall()
            self.assertEqual(['holdout', 'explicit-protected'],
                             [json.loads(row['payload'])['id'] for row in saved])
            protected = {json.loads(row['payload'])['id']: json.loads(row['payload'])['group'] for row in saved}
            self.assertEqual('protected:explicit-protected', protected['explicit-protected'])

    def test_strict_pre_apply_setting_does_not_change_audit(self):
        self.policy['automation']['ab_before_apply'] = True
        self.policy['automation']['periodic_review']['mode'] = 'audit'
        self.enroll()
        published = self.publish('Use the word correct.')
        self.assertEqual(self.review(1)['items'][0]['status'], 'audited')
        self.assertEqual(self.quality_calls, [(published['candidate_hash'], None)])
        self.assertEqual(self.optimizer_calls, [])

    def test_periodic_publication_uses_skill_specific_codex_approval(self):
        self.publish('Use the word correct.')
        binary = self.home / 'codex'
        binary.write_bytes(b'\x7fELF synthetic preview executable')
        binary.chmod(0o700)
        del self.policy['automation']['harnesses']
        self.policy['skills'] = {
            'fixture-skill': {'harnesses': {'codex': {'model': 'executor', 'binary': str(binary)}}},
        }
        self.enroll()
        config = learning.config_for(self.project)
        self.assertIn('binary', config['approval']['fixture-skill'])
        self.assertIsNone(config['automation_inputs']['binary'])
        self.assertEqual(self.review(1)['items'][0]['status'], 'audited')

        self.publish('Use the word incorrect.')
        item = self.review(2, approved_binary=binary)['items'][0]
        self.assertEqual(item['status'], 'applied', item.get('reason'))
        self.assertEqual(tree_hash(self.live), item['published_hash'])

    def test_missing_approved_cases_does_not_invoke_a_model(self):
        self.policy['automation'].pop('cases')
        self.enroll()
        self.publish('Use the word correct.')
        item = self.review(1)['items'][0]
        self.assertEqual(item['status'], 'blocked')
        self.assertIn('Approve train and independent holdout', item['reason'])
        self.assertEqual(self.quality_calls, [])
        self.assertEqual(self.optimizer_calls, [])

    def test_improve_can_use_a_regression_from_an_earlier_audit(self):
        self.policy['automation']['periodic_review']['mode'] = 'audit'
        self.enroll()
        self.publish('Use the word correct.')
        self.review(1)
        self.publish('Use the word incorrect.')
        self.assertEqual(len(self.review(2)['items'][0]['regressions']), 2)
        self.assertEqual(self.optimizer_calls, [])
        self.policy['automation']['periodic_review']['mode'] = 'improve'
        self.enroll()
        self.assertEqual(self.review(3)['items'][0]['status'], 'applied')
        self.assertEqual(len(self.quality_calls), 3)
        self.assertEqual(len(self.optimizer_calls), 1)

    def audit_multi_publication_regression(self):
        self.policy['automation']['periodic_review']['mode'] = 'audit'
        self.enroll()
        passing = self.publish('Use the word correct.')
        self.review(1)
        self.publish('Use the word incorrect.')
        newest = self.publish('Still use the wrong word.')

        audited = self.review(2)['items'][0]
        self.assertEqual(len(audited['publications']), 2)
        self.assertEqual(len(audited['regressions']), 2)
        self.assertEqual(audited['previous_hash'], passing['candidate_hash'])
        self.assertEqual(self.optimizer_calls, [])
        return passing, newest

    def test_improve_retains_the_predecessor_of_a_multi_publication_audit(self):
        passing, newest = self.audit_multi_publication_regression()
        self.policy['automation']['periodic_review']['mode'] = 'improve'
        self.enroll()
        improved = self.review(3)['items'][0]
        self.assertEqual(improved['previous_hash'], passing['candidate_hash'])
        self.assertEqual(self.quality_calls[-2], (newest['candidate_hash'], passing['candidate_hash']))
        self.assertEqual(improved['status'], 'applied', improved.get('reason'))
        self.assertEqual(len(self.optimizer_calls), 1)
        self.assertEqual(tree_hash(self.live), improved['published_hash'])
        self.assertEqual(self.review(4)['status'], 'empty')

    def test_improve_recovers_the_predecessor_from_a_legacy_audit(self):
        passing, _ = self.audit_multi_publication_regression()
        with learning.connection(learning.config_for(self.project)) as db:
            db.execute('UPDATE learning_periodic_seen SET audit_start_event_id = NULL')

        self.policy['automation']['periodic_review']['mode'] = 'improve'
        self.enroll()
        improved = self.review(3)['items'][0]
        self.assertEqual(improved['previous_hash'], passing['candidate_hash'])
        self.assertEqual(improved['status'], 'applied', improved.get('reason'))
        self.assertEqual(len(self.optimizer_calls), 1)

    def test_improve_carries_a_regression_across_a_new_publication(self):
        passing, _ = self.audit_multi_publication_regression()
        newest = self.publish('Keep using the wrong word.')

        self.policy['automation']['periodic_review']['mode'] = 'improve'
        self.enroll()
        improved = self.review(3)['items'][0]
        self.assertEqual(improved['previous_hash'], passing['candidate_hash'])
        self.assertEqual(self.quality_calls[-2], (newest['candidate_hash'], passing['candidate_hash']))
        self.assertEqual(improved['status'], 'applied', improved.get('reason'))
        self.assertEqual(len(self.optimizer_calls), 1)
        self.assertEqual(self.review(4)['status'], 'empty')

    def test_missing_legacy_audit_does_not_consume_the_regression(self):
        passing, _ = self.audit_multi_publication_regression()
        config = learning.config_for(self.project)
        report_path = config['state'] / 'periodic-reviews' / '2' / 'report.json'
        report = report_path.read_bytes()
        report_path.unlink()
        with learning.connection(config) as db:
            db.execute('UPDATE learning_periodic_seen SET audit_start_event_id = NULL')
        called = len(self.quality_calls)
        self.policy['automation']['periodic_review']['mode'] = 'improve'
        self.enroll()

        blocked = self.review(3)['items'][0]
        self.assertEqual(blocked['status'], 'blocked')
        self.assertIn('baseline', blocked['reason'])
        self.assertEqual(len(self.quality_calls), called)
        self.assertEqual(self.optimizer_calls, [])

        other = self.live.with_name('next-skill')
        self.skill(other, 'Prepare the independent follow-up fixture.')
        metadata = other / 'SKILL.md'
        metadata.write_text(metadata.read_text().replace('name: fixture-skill', 'name: next-skill'))
        config = learning.config_for(self.project)
        config['skills']['next-skill'].update(train='train.json', holdout='holdout.json')
        groups = periodic.list_pending_publications(config['state'])
        other_event = {**groups[0]['events'][-1], 'event_id': 'next-event', 'name': 'next-skill',
                       'after_hash': tree_hash(other)}
        groups.append({'target': str(other), 'events': [other_event]})
        policy = {**config['automation']['periodic_review'], 'max_skills_per_batch': 1}
        with (learning.connection(config) as db,
              patch('scripts.learning_periodic.list_pending_publications', return_value=groups)):
            self.assertEqual([plan['name'] for plan in periodic._plans(config, db, policy)], ['next-skill'])

        report_path.write_bytes(report)
        improved = next(item for item in self.review(4)['items'] if item['name'] == 'fixture-skill')
        self.assertEqual(improved['previous_hash'], passing['candidate_hash'])
        self.assertEqual(improved['status'], 'applied', improved.get('reason'))
        self.assertEqual(len(self.optimizer_calls), 1)

    def test_owner_fix_after_audit_clears_the_regression(self):
        passing, _ = self.audit_multi_publication_regression()
        self.publish('Use the word correct after the owner fixed the task.')
        self.policy['automation']['periodic_review']['mode'] = 'improve'
        self.enroll()

        checked = self.review(3)['items'][0]
        self.assertEqual(checked['previous_hash'], passing['candidate_hash'])
        self.assertEqual(checked['regressions'], [])
        self.assertEqual(self.optimizer_calls, [])
        self.assertEqual(self.review(4)['status'], 'empty')

    def test_periodic_successor_does_not_inherit_an_older_regression(self):
        self.audit_multi_publication_regression()
        self.policy['automation']['periodic_review']['mode'] = 'improve'
        self.enroll()
        self.assertEqual(self.review(3)['items'][0]['status'], 'applied')
        # A recovered publication can become visible before its old review is marked considered.
        with learning.connection(learning.config_for(self.project)) as db:
            db.execute('UPDATE learning_periodic_seen SET considered_improvement = 0')

        self.assertEqual(self.review(4)['status'], 'empty')
        self.assertEqual(len(self.optimizer_calls), 1)

    def test_saved_audit_does_not_run_on_a_later_publication_of_the_same_content(self):
        self.policy['automation']['periodic_review']['mode'] = 'audit'
        self.enroll()
        self.skill(self.live, 'Start with fixture A.')
        first = self.publish('Use the word correct.')
        self.interrupt_audit(1)
        self.publish('Review fixture C.')
        latest = self.publish('Use the word correct.')
        self.assertEqual(first['candidate_hash'], latest['candidate_hash'])
        self.assertNotEqual(first['id'], latest['id'])

        item = self.review(1)['items'][0]
        self.assertEqual(self.quality_calls, [])
        self.assertEqual(item['status'], 'blocked')
        self.assertIn('publication', item['reason'])
        self.assertEqual(self.review(2)['items'][0]['status'], 'audited')
        self.assertEqual(len(self.quality_calls), 1)

    def test_multiple_publications_compare_the_entire_window(self):
        older = self.publish('Use the word correct.')
        self.review(1)
        self.policy['automation']['periodic_review']['mode'] = 'audit'
        self.enroll()
        self.publish('Make no change to the result.')
        newest = self.publish('Use the word incorrect.')
        item = self.review(2)['items'][0]
        self.assertEqual(len(item['publications']), 2)
        self.assertEqual(self.quality_calls[-1], (newest['candidate_hash'], older['candidate_hash']))

    def test_holdout_and_concurrent_edit_block_publication(self):
        holdout = self.project / 'holdout.json'
        data = json.loads(holdout.read_text(encoding='utf-8'))
        data['evals'][0]['protect'] = True
        write_json(holdout, data)
        self.enroll()
        self.publish('Use the word correct.')
        self.review(1)
        broken = self.publish('Use the word incorrect.')
        self.fail_holdout = True
        item = self.review(2)['items'][0]
        self.assertEqual(item['status'], 'regressed_candidate')
        self.assertEqual(tree_hash(self.live), broken['candidate_hash'])
        self.publish('Use the word correct again.')
        self.review(3)
        self.publish('Use the word incorrect twice.')
        self.fail_holdout = False
        self.change_during_verification = True
        item = self.review(4)['items'][0]
        self.assertEqual(item['status'], 'blocked')
        self.assertIn('The owner changed', (self.live / 'SKILL.md').read_text(encoding='utf-8'))
