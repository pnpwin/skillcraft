import hashlib
import io
import json
import shutil
from contextlib import closing, nullcontext, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_linked_publication as linked, learning_worker
from scripts.learning_observations import write_observation
from scripts.runtime import require_model_consent as actual_consent, run_model as dispatch_model
from scripts.utils import read_json, tree_hash, write_json


class LinkedPublicationTest(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        home = base / 'home'
        home.mkdir()
        self.enterContext(patch.object(Path, 'home', return_value=home))
        self.enterContext(patch.dict('os.environ', {learning.INTERNAL: '0'}))
        self.project = base / 'project'
        self.project.mkdir()
        (self.project / '.git').mkdir()
        self.source_root = base / 'shared'
        self.target = self.source_root / 'skills' / 'meeting-actions'
        self.target.mkdir(parents=True)
        self.alias = self.project / '.agents' / 'skills' / self.target.name
        self.alias.parent.mkdir(parents=True)
        self.alias.symlink_to(self.target, target_is_directory=True)
        self.original = ('---\nname: meeting-actions\ndescription: Create action lists from meeting notes.\n'
                         '---\n\nList each action.\n')
        (self.target / 'SKILL.md').write_text(self.original, encoding='utf-8')
        self.original_hash = tree_hash(self.target)
        learning.enroll_automatic_policy(self.project, 'codex', 'fixture-model')
        self.review = self.enterContext(patch.object(learning_worker, 'run_model', side_effect=self.approve_review))
        self.enterContext(patch.object(learning_worker, 'approved_runner', return_value=nullcontext()))
        self.native = self.enterContext(
            patch('scripts.learning_candidates.native_catalog_probe', return_value=self.native_probe))
        self.consent = self.enterContext(patch('scripts.runtime.require_model_consent'))
        self.optimizer = self.enterContext(
            patch('scripts.runtime.run_model', side_effect=AssertionError('Unexpected proposal model')))
        self.enterContext(patch.object(learning, 'wake'))

    def enroll(self, mode, *, auto_apply=True, strict=False):
        path = self.project / learning.CONFIG
        raw = json.loads(path.read_text(encoding='utf-8'))
        raw['automation'].update(auto_apply=auto_apply, ab_before_apply=strict)
        raw['automation'].pop('periodic_review', None)
        raw['linked_skill_roots'] = [str(self.source_root)]
        raw['skills'] = {self.target.name: {'source': str(self.alias.relative_to(self.project))}}
        if mode:
            raw['skills'][self.target.name]['linked_publication'] = {
                'mode': mode, 'target': str(self.target), 'patch_root': str(self.source_root),
            }
        path.write_text(json.dumps(raw), encoding='utf-8')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        return learning.config_for(self.project)

    def record(self, config):
        with learning.connection(config) as db:
            write_observation(db, 'codex', 'chat', 'turn-1', 'review-1', 'correction',
                              self.target.name, 'case-1', bindings={self.target.name: self.original_hash},
                              excerpt='How to do it: Always also include owner labels for every action.',
                              details={'prompt': 'Create an action list from meeting notes.',
                                       'answer': 'Each action is listed.', 'review_turn': 'review-1'})

    def work(self, config):
        self.record(config)
        return self.batch_result(config)

    @staticmethod
    def batch_result(config):
        report = learning_worker.work(config)
        return report.get('learning', report)['items'][0]['result']['candidate']

    @staticmethod
    def native_probe(target, *, harness):
        return {'harness': harness, 'path': str(target), 'hash': tree_hash(target), 'enabled': True}

    def approve_review(self, prompt, output, _model, **kwargs):
        self.assertTrue(kwargs['text_only'])
        request = json.loads(prompt.split('\n', 1)[1])
        proposal = {'verdict': 'approve', 'summary': 'The complete diff implements the rule.',
                    'coverage': [
                        {**{key: change[key] for key in ('change_id', 'source_anchor', 'candidate_anchor')},
                         'verdict': 'approve', 'rationale': 'The addition implements the supplied rule.'}
                        for change in request['changes']]}
        output.mkdir(parents=True, exist_ok=True)
        (output / 'response.txt').write_text(json.dumps(proposal), encoding='utf-8')
        return {'status': 'completed'}

    def test_rejected_linked_review_is_charged_once_to_its_own_batch(self):
        from scripts.learning_resources import aggregate_batch_resources

        config = self.enroll('linked_proposal')
        def rejected(*args, **kwargs):
            output = args[1]
            output.mkdir(parents=True, exist_ok=True)
            write_json(output / 'run.json', {'status': 'completed', 'harness': 'codex'})
            write_json(output / 'usage.json', {'executor': {'total_tokens': 12737}})
            raise ValueError('reviewer did not approve the revision')
        self.review.side_effect = rejected
        self.record(config)
        report = learning_worker.work(config)
        batch = report.get('learning', report)
        item, = batch['items']
        self.assertEqual('needs_review', item['result']['status'])
        self.assertEqual(tree_hash(self.target), self.original_hash)
        self.assertEqual(batch['resources']['summary']['model_runs'], 1)
        self.assertEqual(batch['resources']['phases']['linked-review']['tokens']['known_sum'], 12737)
        duplicate = aggregate_batch_resources(config, batch['batch_id'], [item, item])
        self.assertEqual(duplicate['summary']['model_runs'], 1)
        other = aggregate_batch_resources(config, batch['batch_id'] + 100, [item])
        self.assertEqual(other['summary']['model_runs'], 0)

    def test_source_policy_without_owner_approval_blocks_linked_review(self):
        config = self.enroll(linked.AUTO_APPLY)
        write_json(self.source_root / learning.CONFIG, {'schema_version': 1, 'enabled': True})
        result = self.work(config)
        self.assertEqual('needs_review', result['status'], result)
        self.review.assert_not_called()
        self.assertEqual(tree_hash(self.target), self.original_hash)

    def enroll_owner(self):
        name = self.target.name
        write_json(self.source_root / learning.CONFIG, {
            'schema_version': 1, 'enabled': True,
            'skills': {name: {'source': str(self.target.relative_to(self.source_root))}},
        })
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.source_root)]), 0)
        return learning.config_for(self.source_root)

    def test_owner_revocation_during_transient_backoff_stops_review(self):
        from scripts import runtime
        config = self.enroll(linked.AUTO_APPLY)
        owner = self.enroll_owner()
        self.consent.side_effect = actual_consent
        self.review.side_effect = dispatch_model

        def revoke(_delay):
            write_json(owner['state'] / 'enabled', {})

        with (patch('scripts.learning_retries.time.sleep', side_effect=revoke),
              patch.object(runtime, '_run_once', return_value={'status': 'timeout'}) as call):
            result = self.work(config)
        self.assertEqual('needs_review', result['status'], result)
        self.assertEqual(1, call.call_count)
        self.assertEqual(tree_hash(self.target), self.original_hash)

    def test_owner_protected_session_text_outside_skill_files_stays_private(self):
        import sqlite3
        from scripts import runtime
        config = self.enroll(linked.AUTO_APPLY)
        owner = self.enroll_owner()
        with closing(sqlite3.connect(owner['state'] / 'journal.sqlite')) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS protected_session_cases(payload TEXT)')
            db.execute('INSERT INTO protected_session_cases(payload) VALUES (?)', (
                json.dumps({'id': 'held', 'prompt': 'Use the withheld condition to calculate a separate total.'}),))
        with runtime.model_inputs(), patch.object(runtime, '_run_once') as call:
            linked.owner_guard(config, self.target.name, self.target)
            for field in ('training', 'training_checks', 'task_evidence'):
                with self.assertRaisesRegex(PermissionError, 'holdout'):
                    dispatch_model(json.dumps({field: ['Use the withheld condition to calculate a separate total.']}),
                                      self.source_root / 'attempt', 'fixture', mode='judge')
            call.assert_not_called()

    def test_approved_source_owner_holdout_blocks_linked_text(self):
        config = self.enroll(linked.AUTO_APPLY)
        name = self.target.name
        self.enroll_owner()
        from scripts.learning_experience import holdout_resource_guard

        def protect(owner):
            if owner['root'] == self.source_root:
                return lambda path, data: data == self.original.encode()
            return holdout_resource_guard(owner)
        self.assertFalse(linked.owner_guard(config, name, self.target)(self.target / 'SKILL.md', None))
        with patch('scripts.learning_experience.holdout_resource_guard', side_effect=protect):
            result = self.work(config)
        self.assertEqual('needs_review', result['status'], result)
        self.review.assert_not_called()
        self.assertEqual(tree_hash(self.target), self.original_hash)

    def test_reflect_proposal_is_checkout_relative_and_never_activates(self):
        config = self.enroll(linked.PROPOSAL)
        result = self.work(config)
        self.assertEqual(result['status'], 'linked_patch_ready', result)
        self.assertEqual(tree_hash(self.target), self.original_hash)
        self.assertTrue(self.alias.is_symlink())
        diff = Path(result['patch']).read_text(encoding='utf-8')
        self.assertIn('a/skills/meeting-actions/SKILL.md', diff)
        self.assertIn('+Always also include owner labels for every action.', diff)
        self.assertNotIn(str(self.source_root), diff)
        proposal = read_json(Path(result['proposal']))
        self.assertIn('patch_reconstructed_candidate', proposal['checks'])
        draft = proposal['pull_request']
        self.assertIn('meeting-actions', draft['title'])
        self.assertIn(proposal['patch_sha256'], draft['body'])
        self.assertNotIn(str(self.source_root), json.dumps(draft))
        self.assertEqual(proposal['source_hash'], self.original_hash)
        self.review.assert_called_once()
        self.native.assert_not_called()

    def test_patch_replay_uses_system_git_and_a_minimal_environment(self):
        config = self.enroll(linked.PROPOSAL)
        with (patch.dict('os.environ', {'SKILLCRAFT_UNRELATED_SETTING': 'value', 'PATH': ''}),
              patch.object(linked.subprocess, 'run', wraps=linked.subprocess.run) as run):
            result = self.work(config)
        self.assertEqual('linked_patch_ready', result['status'], result)
        calls = [call for call in run.call_args_list if Path(call.args[0][0]).name == 'git']
        self.assertEqual(['diff', 'apply'], [call.args[0][1] for call in calls])
        for call in calls:
            self.assertTrue(Path(call.args[0][0]).is_absolute())
            self.assertNotIn('SKILLCRAFT_UNRELATED_SETTING', call.kwargs['env'])
            self.assertEqual('1', call.kwargs['env']['GIT_CONFIG_NOSYSTEM'])

    def test_autonomous_exchange_does_not_create_curator_files_in_the_linked_checkout(self):
        config = self.enroll(linked.AUTO_APPLY)
        self.enroll_owner()
        state = self.source_root / '.skillcraft' / 'curator'
        self.assertFalse(state.exists())
        result = self.work(config)
        self.assertEqual(result['status'], 'applied', result)
        self.assertFalse(state.exists())

    def test_linked_apply_respects_the_source_owners_pin_during_review(self):
        self.check_owner_pin('explicit')

    def test_linked_apply_respects_a_curator_pin_without_enrollment(self):
        self.check_owner_pin('manual')

    def test_linked_apply_respects_a_managed_pin_without_project_markers(self):
        self.check_owner_pin('managed')

    def check_owner_pin(self, scope):
        from scripts.learning_curator import dispatch
        from scripts.learning_defaults import enroll_native_scope

        target = self.source_root / '.agents' / 'skills' / self.target.name
        target.parent.mkdir(parents=True)
        self.target.rename(target)
        self.target = target
        self.alias.unlink()
        self.alias.symlink_to(target, target_is_directory=True)
        config = self.enroll(linked.AUTO_APPLY)
        if scope == 'explicit':
            self.enroll_owner()
        elif scope == 'managed':
            self.assertEqual(self.source_root, enroll_native_scope(self.source_root, 'codex', 'fixture-model'))

        def approve(*args, **kwargs):
            decision = self.approve_review(*args, **kwargs)
            dispatch('pin', root=self.source_root, skill=target.name, source=str(target.relative_to(self.source_root)))
            return decision

        self.review.side_effect = approve
        result = self.work(config)
        self.assertEqual(tree_hash(self.target), self.original_hash)
        self.assertEqual(result['status'], 'linked_patch_ready')
        self.assertFalse((config['state'] / 'linked-pending.json').exists())
        self.native.assert_not_called()

    def test_reflect_auto_apply_verifies_catalog_and_cli_rolls_back(self):
        config = self.enroll(linked.AUTO_APPLY)
        result = self.work(config)
        self.assertEqual(result['status'], 'applied', result)
        self.assertEqual(result['promotion']['after_hash'], tree_hash(self.target))
        self.assertTrue(result['catalogs']['codex']['verified'])
        self.assertTrue(self.alias.is_symlink())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['rollback', str(self.project), '--linked', result['linked_id']]), 0)
        self.assertEqual(tree_hash(self.target), self.original_hash)

    def test_project_auto_apply_without_source_grant_does_not_authorize_publication(self):
        config = self.enroll(None)
        self.assertFalse(config['skills'][self.target.name]['auto_apply'])
        self.assertIsNone(config['linked_publication_approval'])
        self.record(config)
        with learning.connection(config) as db:
            rows = db.execute('SELECT * FROM observations').fetchall()
            self.assertIsNone(linked.reflect_linked(
                config, db, self.target.name, rows, [{}], {self.target.name: self.original_hash}, 'a' * 64))
        self.assertEqual(tree_hash(self.target), self.original_hash)

    def test_source_auto_apply_requires_project_auto_apply(self):
        config = self.enroll(linked.AUTO_APPLY, auto_apply=False)
        result = self.work(config)
        self.assertEqual(result['status'], 'linked_patch_ready', result)
        self.assertEqual(tree_hash(self.target), self.original_hash)
        self.native.assert_not_called()

    def test_malformed_native_receipt_restores_source(self):
        config = self.enroll(linked.AUTO_APPLY)
        self.native.side_effect = TypeError('Unexpected native catalog field')
        result = self.work(config)
        self.assertEqual('blocked', result['status'])
        self.assertEqual(self.original_hash, tree_hash(self.target))

    def test_opencode_linked_catalog_uses_verified_project_alias(self):
        from scripts.learning_candidates import _opencode_relative_target
        relative = self.alias.relative_to(self.project)
        self.assertEqual(relative, _opencode_relative_target(self.project, self.target, str(relative)))
        with self.assertRaises(RuntimeError):
            _opencode_relative_target(self.project, self.target)
        for alias in (str(self.alias), '../skills/x', '.agents/skills/../other'):
            with self.assertRaises(ValueError):
                _opencode_relative_target(self.project, self.target, alias)
        with self.assertRaises(ValueError):
            _opencode_relative_target(self.project, self.source_root, str(relative))

    def test_failed_catalog_restores_original(self):
        config = self.enroll(linked.AUTO_APPLY)
        self.native.return_value = lambda _target, *, harness: {'harness': harness, 'enabled': False}
        result = self.work(config)
        self.assertEqual(result['status'], 'blocked', result)
        self.assertIn('did not resolve', result['reason'])
        self.assertEqual(tree_hash(self.target), self.original_hash)

    def test_successful_catalog_does_not_confirm_an_identical_owner_replacement(self):
        config = self.enroll(linked.AUTO_APPLY)
        installed = self.source_root / 'previous-installation'

        def replace(target, *, harness):
            target.rename(installed)
            shutil.copytree(installed, target)
            return self.native_probe(target, harness=harness)

        self.native.return_value = replace
        result = self.work(config)
        self.assertEqual(result['status'], 'needs_review', result)
        self.assertEqual(tree_hash(installed), tree_hash(self.target))
        self.assertEqual(linked.tree_modes(installed), linked.tree_modes(self.target))
        self.assertNotEqual(installed.stat().st_ino, self.target.stat().st_ino)
        pending = config['state'] / 'linked-pending.json'
        directory = config['state'] / read_json(pending)['record']
        self.assertFalse((directory / 'publication.json').exists())
        self.native.assert_called_once()

    def test_retarget_after_independent_review_blocks_swap(self):
        config = self.enroll(linked.AUTO_APPLY)
        another = self.source_root / 'another' / self.target.name
        another.mkdir(parents=True)
        (another / 'SKILL.md').write_text(self.original, encoding='utf-8')

        def retarget(*args, **kwargs):
            result = self.approve_review(*args, **kwargs)
            self.alias.unlink()
            self.alias.symlink_to(another, target_is_directory=True)
            return result

        self.review.side_effect = retarget
        result = self.work(config)
        self.assertEqual(result['status'], 'needs_review', result)
        self.assertEqual(tree_hash(another), self.original_hash)
        self.assertEqual(tree_hash(self.target), self.original_hash)
        self.native.assert_not_called()

    def test_strict_reflect_exports_patch_without_skipping_ab_requirement(self):
        config = self.enroll(linked.AUTO_APPLY, strict=True)
        result = self.work(config)
        self.assertEqual(result['status'], 'linked_patch_ready', result)
        self.assertIn('requires an independent A/B run', result['reason'])
        self.assertEqual(tree_hash(self.target), self.original_hash)

    def test_verified_task_pair_exports_owner_proposal_even_with_auto_apply(self):
        config = self.enroll(linked.AUTO_APPLY)
        for folder in ('evals', 'outputs'):
            (self.project / folder).mkdir()
        for label in ('red', 'blue'):
            source = f'evals/{label}.json'
            target = f'outputs/{label}.json'
            rows = [{'account': label, 'version': 2, 'owner': 'latest'},
                    {'account': label, 'version': 1, 'owner': 'prior'},
                    {'account': 'other', 'version': 1, 'owner': 'stable'}]
            write_json(self.project / source, rows)
            prompt = (f'Read the JSON array from {source}. For each "account" keep the whole row with the greatest '
                      f'numeric "version", regardless of file order. Write the resulting JSON array to {target}.')
            learning.observe(self.project, 'codex', label, label, 'user', prompt, [])
            write_json(self.project / target, [rows[0], rows[2]])
            event = {'tool': 'command', 'status': 'unknown', 'completed': True, 'id': label,
                     'native_command': {'command': f"jq 'group_by(.account) | map(max_by(.version))' {source} > {target}",
                                        'output': '', 'cwd': str(self.project), 'exit_code': 0, 'start': 1, 'end': 2}}
            learning.observe(self.project, 'codex', label, label, 'assistant', 'A' * 900,
                             learning.source_inventory(config), tool_events=[event])

        def propose(prompt, output, _model, **kwargs):
            self.assertTrue(kwargs['text_only'])
            material, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])
            self.assertEqual(len(material['turns']), 2)
            matching, = [entry for entry in material['catalog'] if entry['name'] == self.target.name]
            self.assertTrue(matching['linked_proposal'])
            examples = [{'id': task['id'], 'input': task['request'].split(' from ')[1].split('. ')[0],
                         'result': task['verified_expectations'][0], 'failure': '', 'basis': 'native'}
                        for task in material['turns']]
            output.mkdir(parents=True, exist_ok=True)
            write_json(output / 'response.txt', {
                'decision': 'draft', 'reason': 'Selecting the greatest version resolves conflicting account rows.',
                'rule': 'Keep the whole row with the greatest numeric version for each account.',
                'applies_when': 'When selecting the latest account owner from a ledger.',
                'source_ids': [example['id'] for example in examples], 'examples': examples,
                'matches': [self.target.name], 'name': '', 'skill_md': '', 'old_text': 'List each action.',
                'new_text': 'List each action. Keep the whole row with the greatest numeric version for each account.',
            })
            return {'status': 'completed'}

        self.optimizer.side_effect = propose
        result = self.batch_result(config)
        self.assertEqual(result['status'], 'linked_patch_ready', result)
        self.assertEqual(tree_hash(self.target), self.original_hash)
        self.assertEqual(len(result['task_results']), 2)
        self.assertIn('greatest version', read_json(Path(result['proposal']))['rationale'])
        self.review.assert_called_once()
        self.native.assert_not_called()

    def test_owner_rollback_preserves_later_source_edit(self):
        config = self.enroll(linked.AUTO_APPLY)
        result = self.work(config)
        self.assertEqual(result['status'], 'applied', result)
        markdown = self.target / 'SKILL.md'
        markdown.write_text(markdown.read_text(encoding='utf-8') + '\nPreserve this newer edit.\n',
                            encoding='utf-8')
        later = tree_hash(self.target)
        with self.assertRaisesRegex(ValueError, 'source changed after promotion'):
            linked.rollback_reflect(config, result['linked_id'])
        self.assertEqual(tree_hash(self.target), later)

    def test_resume_restores_swap_interrupted_before_native_catalog_receipt(self):
        config = self.enroll(linked.AUTO_APPLY)

        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt

        self.native.side_effect = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.work(config)
        publication, = (config['state'] / 'linked-patches').iterdir()
        self.assertNotEqual(tree_hash(self.target), self.original_hash)
        self.assertFalse((publication / 'publication.json').exists())
        self.native.reset_mock(side_effect=True)
        self.native.return_value = self.native_probe
        result = self.batch_result(config)
        self.assertEqual(result['status'], 'blocked', result)
        self.assertIn('restored', result['reason'])
        self.assertEqual(tree_hash(self.target), self.original_hash)
        self.review.assert_called_once()

    def test_revoked_linked_recovery_preserves_identical_replacement(self):
        config = self.enroll(linked.AUTO_APPLY)
        self.native.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.work(config)
        installed = self.source_root / 'previous-installation'
        self.target.rename(installed)
        shutil.copytree(installed, self.target)
        self.assertNotEqual(installed.stat().st_ino, self.target.stat().st_ino)
        self.assertEqual(tree_hash(installed), tree_hash(self.target))
        (self.project / learning.CONFIG).unlink()
        with self.assertRaisesRegex(ValueError, 'rollback_identity_mismatch'):
            learning_worker.recover_revoked_scope(self.project)
        self.assertEqual(tree_hash(installed), tree_hash(self.target))
        self.assertTrue((config['state'] / 'linked-pending.json').is_file())

    def test_project_change_while_waiting_for_a_linked_rollback_preserves_the_intent(self):
        from scripts import learning_promotion

        config = self.enroll(linked.AUTO_APPLY)
        self.native.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.work(config)
        pending = config['state'] / 'linked-pending.json'
        intent = pending.read_bytes()
        active = tree_hash(self.target)
        acquire = learning_promotion._lock

        def wait(state):
            self.project.rename(self.project.with_name('away'))
            self.project.mkdir()
            return acquire(state)

        with patch.object(learning_promotion, '_lock', wait), self.assertRaises(learning.ProjectChanged):
            learning_worker.recover_revoked_scope(self.project)
        self.assertEqual(tree_hash(self.target), active)
        self.assertEqual(pending.read_bytes(), intent)

    def test_unverified_swap_is_restored_even_after_policy_removal(self):
        config = self.enroll(linked.AUTO_APPLY)
        self.native.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.work(config)
        pending = config['state'] / 'linked-pending.json'
        intent = pending.read_bytes()
        self.assertNotEqual(tree_hash(self.target), self.original_hash)
        (self.project / learning.CONFIG).unlink()
        self.assertEqual(1, len(learning_worker.recover_revoked_scope(self.project)))
        self.assertEqual(tree_hash(self.target), self.original_hash)
        # A crash can also leave the marker in place after rollback was recorded.
        pending.write_bytes(intent)
        restored = self.target.stat().st_ino
        self.assertEqual([], learning_worker.recover_revoked_scope(self.project))
        self.assertFalse(pending.exists())
        self.assertEqual(self.target.stat().st_ino, restored)

    def test_invalid_terminal_receipt_preserves_linked_marker_and_tree(self):
        config = self.enroll(linked.AUTO_APPLY)
        self.native.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.work(config)
        pending = config['state'] / 'linked-pending.json'
        saved_intent = pending.read_bytes()
        directory = config['state'] / read_json(pending)['record']
        publication = directory / 'publication.json'
        active = tree_hash(self.target)
        inode = self.target.stat().st_ino
        self.assertNotEqual(active, self.original_hash)
        for document in ('invalid JSON', '{"status":"qualified"}',
                         '{"status":"applied","promotion":{}}',
                         '{"status":"blocked","rollback":{"source":"/another/skill"}}',
                         json.dumps({'status': 'blocked', 'rollback': {
                             'source': str(self.target), 'status': 'already_restored'}})):
            with self.subTest(document=document):
                pending.write_bytes(saved_intent)
                publication.write_text(document)
                with self.assertRaises(ValueError):
                    linked.recover_pending(config)
                self.assertEqual(pending.read_bytes(), saved_intent)
                self.assertEqual(publication.read_text(), document)
                self.assertEqual(tree_hash(self.target), active)
                self.assertEqual(self.target.stat().st_ino, inode)

    def _recover_terminal_receipt(self, expected_status):
        config = self.enroll(linked.AUTO_APPLY)
        if expected_status == 'blocked':
            self.native.return_value = lambda _target, *, harness: {'harness': harness, 'enabled': False}
        pending = config['state'] / 'linked-pending.json'
        unlink = Path.unlink

        def interrupt(path, *args, **kwargs):
            if path == pending:
                raise KeyboardInterrupt
            return unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', interrupt), self.assertRaises(KeyboardInterrupt):
            self.work(config)
        directory = config['state'] / read_json(pending)['record']
        terminal = directory / 'publication.json'
        saved = terminal.read_bytes()
        self.assertEqual(expected_status, read_json(terminal)['status'])
        active, inode = tree_hash(self.target), self.target.stat().st_ino
        self.assertEqual(expected_status == 'blocked', active == self.original_hash)
        self.assertEqual([], linked.recover_pending(config))
        self.assertFalse(pending.exists())
        self.assertEqual(terminal.read_bytes(), saved)
        self.assertEqual(tree_hash(self.target), active)
        self.assertEqual(self.target.stat().st_ino, inode)
        self.native.assert_called_once()

    def test_linked_completion_removes_marker_after_successful_catalog_receipt(self):
        self._recover_terminal_receipt('applied')

    def test_linked_completion_removes_marker_after_catalog_rollback_receipt(self):
        self._recover_terminal_receipt('blocked')

    def test_interrupted_reflect_owner_edit_does_not_stop_unrelated_work(self):
        from scripts import learning_scheduler as scheduler

        config = self.enroll(linked.AUTO_APPLY)
        self.native.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.work(config)
        marker = config['state'] / 'linked-pending.json'
        saved = marker.read_bytes()
        self.assertTrue(read_json(marker)['record'].startswith('linked-patches/'))
        (self.target / 'manual.txt').write_text('Owner edit.\n')
        edited = tree_hash(self.target), self.target.stat().st_ino
        policy = read_json(self.project / learning.CONFIG)
        policy['exclude'] = [self.target.name]
        policy.pop('skills')
        policy['automation']['scheduler'] = {'enabled': True, 'idle_minutes': 1}
        write_json(self.project / learning.CONFIG, policy)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        current = learning.config_for(self.project)
        self.assertTrue(scheduler._publication_enabled(current))
        self.assertNotIn(self.target.name, current['skills'])
        self.assertTrue(scheduler.register(current))
        scheduler._note_activity(current)
        with (patch.object(learning, 'wake', return_value=object()) as wake,
              patch.object(scheduler.time, 'time', return_value=scheduler.time.time() + 120)):
            marker.write_text('{}')
            self.assertEqual(scheduler.tick()['scopes'][0]['reason'], 'publication_recovery_blocked')
            wake.assert_not_called()
            marker.write_bytes(saved)
            status = scheduler.tick()['scopes'][0]
            self.assertEqual(status['reason'], 'started')
            self.assertEqual(status['publication_recovery'], 'publication_recovery_blocked')
            wake.assert_called_once_with(current, scheduler=True)
        outcome = learning_worker.work(current)
        self.assertEqual(outcome['status'], 'done')
        self.assertEqual(outcome['items'][0]['result']['status'], 'approval_changed')
        self.assertEqual(marker.read_bytes(), saved)
        self.assertEqual((tree_hash(self.target), self.target.stat().st_ino), edited)
        self.native.assert_called_once()
        self.review.assert_called_once()

    def test_missing_swap_receipt_requires_the_original_linked_tree(self):
        from scripts import learning_promotion

        config = self.enroll(linked.AUTO_APPLY)
        with (patch.object(learning_promotion, '_atomic_exchange', side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.work(config)
        pending = config['state'] / 'linked-pending.json'
        saved = pending.read_bytes()
        directory = config['state'] / read_json(pending)['record']
        (directory / 'promotion.json').unlink()
        self.assertFalse((directory / 'publication.json').exists())
        owner_file = self.target / 'owner.txt'
        owner_file.write_text('Unverified change.\n')
        edited = tree_hash(self.target)
        with self.assertRaises(ValueError):
            linked.recover_pending(config)
        self.assertEqual(pending.read_bytes(), saved)
        self.assertEqual(tree_hash(self.target), edited)
        owner_file.unlink()
        self.assertEqual(tree_hash(self.target), self.original_hash)
        self.assertEqual(linked.recover_pending(config), [])
        self.assertFalse(pending.exists())
        self.native.assert_not_called()

    def test_linked_completion_proves_baseline_when_exchange_never_happened(self):
        from scripts import learning_promotion

        config = self.enroll(linked.AUTO_APPLY)
        with patch.object(learning_promotion, '_atomic_exchange', side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.work(config)
        pending = config['state'] / 'linked-pending.json'
        directory = config['state'] / read_json(pending)['record']
        intent = pending.read_bytes()
        inode = self.target.stat().st_ino
        self.assertEqual([directory.name], linked.recover_pending(config))
        self.assertEqual('already_restored', read_json(directory / 'publication.json')['rollback']['status'])
        pending.write_bytes(intent)
        self.assertEqual([], linked.recover_pending(config))
        self.assertFalse(pending.exists())
        self.assertEqual(tree_hash(self.target), self.original_hash)
        self.assertEqual(self.target.stat().st_ino, inode)
        self.native.assert_not_called()

    def test_revoked_project_approval_during_review_leaves_source_untouched(self):
        config = self.enroll(linked.AUTO_APPLY)

        def revoke(*args, **kwargs):
            result = self.approve_review(*args, **kwargs)
            (config['state'] / 'enabled').unlink()
            return result

        self.review.side_effect = revoke
        result = self.work(config)
        self.assertEqual(result['status'], 'needs_review', result)
        self.assertIn('approval changed', result['reason'])
        self.assertEqual(tree_hash(self.target), self.original_hash)
        self.native.assert_not_called()

    def test_scheduled_ab_can_activate_exact_approved_linked_source(self):
        config = self.enroll(linked.AUTO_APPLY, strict=True)
        name = self.target.name
        train = [{'id': 'training', 'prompt': 'Training prompt', 'expectations': ['Keep dates'], 'files': []}]
        holdout = [{'id': 'held', 'prompt': 'Held-out prompt', 'expectations': ['Keep dates'], 'files': []}]
        rows = [{'id': 1, 'kind': 'correction', 'case_id': 'training', 'independent': 'case:training',
                 'note': 'Keep the supplied date.', 'version': self.original_hash, 'reproducible': True}]

        def optimizer_or_review(prompt, output, model, **kwargs):
            if output.name != 'optimizer':
                return self.approve_review(prompt, output, model, **kwargs)
            output.mkdir(parents=True, exist_ok=True)
            write_json(output / 'response.txt', {
                'rationale': 'Preserve dates when listing actions.',
                'changes': [{'path': 'SKILL.md', 'content': self.original + '\nKeep the supplied date.\n'}],
            })
            return {'status': 'completed'}

        def configured(_config, _name, settings, _source, attempt, *_args, **_kwargs):
            evals = attempt / 'evals.json'
            write_json(evals, {'evals': train + holdout})
            return (settings['harnesses'], (train, holdout), evals, hashlib.sha256(evals.read_bytes()).hexdigest(),
                    1, 10, set(), {'training': {}, 'held': {}})

        def quality(_candidate, _evals, workspace, _model, *, repeats, **kwargs):
            write_json(workspace / 'manifest.json', {'controlled': True, 'environment_consistent': True})
            return {'errors': 0, 'validation_errors': [], 'deltas': {
                arm: {'excluded_pairs': [], 'paired_pass_rate': {'n': 2 * repeats}}
                for arm in ('previous_skill', 'without_skill')
            }}

        self.review.side_effect = optimizer_or_review
        with learning.connection(config) as db, \
                patch.object(learning_worker, '_scheduled_session_inputs', return_value=(train, holdout)), \
                patch.object(learning_worker, 'configured_runs', side_effect=configured), \
                patch.object(learning_worker, 'validation_fingerprint', return_value='validation'), \
                patch.object(learning_worker, 'run_quality', side_effect=quality), \
                patch.object(learning_worker, 'grade_matrix', return_value={
                    ('training', 'Keep dates'): {'previous_skill': [False], 'with_skill': [True],
                                                  'deterministic': [True]},
                }), \
                patch('scripts.learning_candidates.render_quality_review', return_value='test-summary'), \
                patch('scripts.learning_triggers.qualify', return_value={'trigger_validation': 'passed'}):
            settings = {**config['skills'][name], 'automation_operation': 'improve', 'automation_topic': name}
            result = learning_worker.scheduled_revision(config, db, name, settings, rows, 1)
        self.assertEqual(result['status'], 'applied', read_json(Path(result['report'])))
        self.assertIn('Keep the supplied date.', (self.target / 'SKILL.md').read_text(encoding='utf-8'))
        self.assertTrue(result['linked_publication']['catalogs']['codex']['verified'])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['rollback', str(self.project), str(result['revision'])]), 0)
        self.assertEqual(tree_hash(self.target), self.original_hash)
