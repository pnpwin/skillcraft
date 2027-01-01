from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json
import os
import socket
import stat
import subprocess
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

import tests
from scripts import hermes_runner, hermes_worker
from scripts.runner_dispatch import DispatchDenied
from scripts.harness import model_ref
from scripts.compliance import assess, runner_hash, skill_hash
from scripts.grade import grade_run
from scripts.grading_store import read_grading
from scripts.utils import digest, read_json, write_json


class HermesRunnerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.profile = self.root / 'profile'
        self.request = {'run_id': 'run', 'model': model_ref('openai-codex:example', 'hermes')}
        self.base = {'run_id': 'run', 'session_id': 'native-session', 'turn_id': 'native-turn',
                     'profile': str(self.profile), 'api_request_id': 'request',
                     'provider': 'openai-codex', 'model': 'example'}
        self.before = {**self.base, 'phase': 'request', 'catalog': [], 'block_sha256': None,
                       'skill_sha256': None, 'tools': ['read_file', 'write_file', 'terminal']}
        self.after = {**self.base, 'phase': 'response', 'response_model': 'example-served'}

    def check(self, before=None, after=None, *, block=None):
        return hermes_runner.check_requests([self.before if before is None else before,
                                             self.after if after is None else after],
                                            self.request, 'native-session', self.profile, block=block)

    def test_baseline_and_rejected_receipts(self):
        self.assertEqual(self.check()['response_models'], ['example-served'])
        for changes in ({'catalog': ['other-skill']}, {'profile': '/another-profile'},
                        {'block_sha256': 'forged'}, {'turn_id': ''}, {'provider': 'other'},
                        {'tools': self.before['tools'] + ['delegate_task']}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.check(before={**self.before, **changes})
        without_block = self.before.copy()
        without_block.pop('block_sha256')
        with self.assertRaises(ValueError):
            self.check(before=without_block)
        with self.assertRaises(ValueError):
            self.check(after={**self.after, 'api_request_id': 'unrelated'})

    def test_repeated_response_with_a_missing_model_is_distinct_from_a_retry(self):
        second = dict(self.before, api_request_id='two')
        final = dict(self.after, api_request_id='two')
        complete = [self.before, self.after, second, final]
        partial = [*complete[:-1], dict(final, response_model=None)]
        for rows, missing in [(complete, False), (partial, True), (complete[:-1], False)]:
            proof = hermes_runner.check_requests(rows, self.request, 'native-session', self.profile, block=None)
            self.assertEqual(proof['response_models'], ['example-served'])
            fields = hermes_runner.response_model_fields(rows, proof)
            self.assertEqual(fields['response_models'], proof['response_models'])
            self.assertEqual(fields.get('partial_response_models', False), missing)

    def test_text_judge_requires_an_empty_native_tool_list(self):
        self.request.update(mode='judge', text_only=True)
        self.assertEqual(self.check(before={**self.before, 'tools': []})['response_models'], ['example-served'])
        for tools in (['read_file', 'write_file'], ['terminal']):
            with self.assertRaises(ValueError):
                self.check(before={**self.before, 'tools': tools})

    def test_judge_mode_is_available_only_for_isolated_structured_text(self):
        from unittest.mock import patch
        from scripts.runtime import run_model

        with tests.isolated_home() as home, patch.dict(os.environ, {'SKILLCRAFT_TEMP': str(home)}):
            output = home / 'assessment'
            options = dict(mode='judge', harness='hermes', output_schema={'type': 'object'})
            with self.assertRaisesRegex(ValueError, 'Unsupported Hermes'):
                run_model('Review the totals.', output, 'fixture:demo', **options)
            with (patch('scripts.runtime.subprocess.Popen', side_effect=RuntimeError('stop before model')),
                  self.assertRaisesRegex(RuntimeError, 'stop before model')):
                run_model('Review the totals.', output, 'fixture:demo', text_only=True, **options)
            request = read_json(output / 'request.json')
            self.assertTrue(request['text_only'])
            self.assertEqual(request['permissions'], [{'action': '*', 'resource': '*', 'effect': 'deny'}])
            self.assertFalse(request['attach_skill'])
            self.assertIsNone(request['skill_id'])

    def test_identical_provider_request_retry_keeps_native_proof(self):
        rows = [self.before, dict(self.before), self.after]
        self.assertEqual(hermes_runner.check_requests(
            rows, self.request, 'native-session', self.profile, block=None), self.check())
        for altered in ([self.before, {**self.before, 'catalog': ['replacement']}, self.after],
                        [self.before, self.after, self.before]):
            with self.assertRaisesRegex(ValueError, 'Invalid native request receipt'):
                hermes_runner.check_requests(
                    altered, self.request, 'native-session', self.profile, block=None)

    def test_complete_native_preload(self):
        path = self.root / 'SKILL.md'
        path.write_text('---\nname: demo\n---\n\nPrivate tool instructions.\n')
        self.request.update(skill_id='demo', skill_path=str(path), skill_sha256=digest(path))
        block = ('[IMPORTANT: The user launched this CLI session with the "demo" skill preloaded. '
                 'Treat its instructions as active guidance for the duration of this session unless the user overrides them.]'
                 f'\n\n{path.read_text().strip()}\n\n[Skill directory: {path.parent}]')
        hashed = hermes_worker.preload_hash(self.request, '', [{'role': 'system', 'content': block}])
        before = {**self.before, 'catalog': ['demo'], 'block_sha256': hashed, 'skill_sha256': digest(path)}
        self.assertEqual(self.check(before=before, block=hashed)['block_sha256'], hashed)
        for changed in (block.replace('Private tool instructions.', 'Modified.'),
                        block.replace(str(path.parent), '/another-skill')):
            with self.assertRaises(ValueError):
                hermes_worker.preload_hash(self.request, changed, [])
        with self.assertRaises(ValueError):
            hermes_worker.preload_hash(self.request, '', [{'role': 'user', 'content': block}])
        with self.assertRaises(ValueError):
            self.check(before={**before, 'skill_sha256': 'invalid'}, block=hashed)
        path.write_text('Modified.')
        with self.assertRaises(ValueError):
            hermes_worker.preload_hash(self.request, block, [])

    def test_natural_selection_requires_native_exact_skill_view(self):
        path = self.root / 'SKILL.md'
        body = '---\nname: demo\ndescription: Native selection fixture.\n---\n\nUse the native action tool.\n'
        path.write_text(body)
        request = {**self.request, 'mode': 'trigger', 'attach_skill': False,
                   'skill_id': 'demo', 'skill_path': str(path), 'skill_sha256': digest(path)}
        args = {'session_id': 'native-session', 'turn_id': 'native-turn', 'request_ids': ['request'],
                'profile': self.profile}
        self.assertEqual(hermes_runner.natural_skill_load([], request, [], **args),
                         {'status': 'not_loaded', 'skill_id': 'demo'})
        use = {'type': 'tool_use', 'tool_call_id': 'load-1', 'name': 'skill_view',
               'input': {'name': 'demo'}}
        result = {'type': 'tool_result', 'tool_call_id': 'load-1', 'name': 'skill_view',
                  'output': json.dumps({'success': True, 'name': 'demo', 'content': body})}
        receipt = {'schema_version': 1, 'run_id': 'run', 'profile': str(self.profile),
                   'session_id': 'native-session', 'turn_id': 'native-turn', 'api_request_id': 'request',
                   'tool_call_id': 'load-1', 'tool_name': 'skill_view', 'skill_id': 'demo',
                   'skill_sha256': request['skill_sha256'],
                   'content_sha256': hermes_worker.sha(body.encode()), 'status': 'ok',
                   'success': True, 'exact_content': True, 'returned_name': 'demo'}
        receipt['receipt_sha256'] = hermes_worker.sha(json.dumps(
            receipt, sort_keys=True, separators=(',', ':')).encode())
        evidence = hermes_runner.natural_skill_load([use, result], request, [receipt], **args)
        self.assertEqual(evidence['status'], 'loaded')
        self.assertEqual(evidence['tool_call_id'], 'load-1')
        self.assertEqual(evidence['content_sha256'], hermes_worker.sha(body.encode()))
        self.assertEqual(hermes_runner.natural_skill_load([], request, [receipt], **args)['status'], 'unknown')
        wrong_name = {**receipt, 'returned_name': 'other'}
        wrong_name['receipt_sha256'] = hermes_worker.sha(json.dumps(
            {key: value for key, value in wrong_name.items() if key != 'receipt_sha256'},
            sort_keys=True, separators=(',', ':')).encode())
        self.assertEqual(hermes_runner.natural_skill_load([use, result], request, [wrong_name], **args)['status'], 'unknown')
        for rows in ([use], [use, {**result, 'is_error': True}],
                     [use, {**result, 'output': '{"success":true}'}],
                     [{**use, 'input': {'name': 'other'}}, result],
                     [use, {**result, 'output': json.dumps({'success': True, 'name': 'demo', 'content': 'tampered'})}],
                     [result], [use, result, result]):
            with self.subTest(rows=rows):
                status = hermes_runner.natural_skill_load(rows, request, [], **args)['status']
                self.assertEqual(status, 'unknown')
        receipt = {**self.before, 'catalog': ['demo'], 'block_sha256': None,
                   'skill_sha256': request['skill_sha256']}
        self.assertEqual(hermes_runner.check_requests([receipt, self.after], request,
                                                       'native-session', self.profile, block=None)['catalog'], ['demo'])
        hermes_worker.reject_preload(request, '', [{'role': 'user', 'content': 'Use skill_view.'}])
        with self.assertRaisesRegex(ValueError, 'must not contain a native preload marker'):
            hermes_worker.reject_preload(request,
                '[IMPORTANT: The user launched this CLI session with the "demo" skill preloaded.]', [])
        self.assertTrue(hermes_worker.natural_skill_tool_allowed('skills_list', {}, request))
        self.assertTrue(hermes_worker.natural_skill_tool_allowed('skill_view', {'name': 'demo'}, request))
        self.assertFalse(hermes_worker.natural_skill_tool_allowed('skill_view', {'name': 'other'}, request))
        self.assertFalse(hermes_worker.natural_skill_tool_allowed('skill_view', {'name': 'demo', 'file_path': 'references/x'}, request))
        self.assertFalse(hermes_worker.natural_skill_tool_allowed('skill_manage', {}, request))
        with self.assertRaises(ValueError):
            hermes_runner.check_requests([self.before, self.after], request,
                                         'native-session', self.profile, block=None)

    def test_natural_selection_uses_untruncated_private_receipt_for_long_skill(self):
        path = self.root / 'SKILL.md'
        body = '---\nname: demo\n---\n\n' + ('large instruction block. ' * 400)
        path.write_text(body)
        request = {**self.request, 'mode': 'trigger', 'attach_skill': False,
                   'skill_id': 'demo', 'skill_path': str(path), 'skill_sha256': digest(path)}
        use = {'type': 'tool_use', 'tool_call_id': 'load-long', 'name': 'skill_view',
               'input': {'name': 'demo'}}
        # stream-json caps tool outputs; the separately captured native hook receipt retains the full hash.
        result = {'type': 'tool_result', 'tool_call_id': 'load-long', 'name': 'skill_view',
                  'output': '{"success":true,"name":"demo","content":"truncated...'}
        expected = body
        receipt = {'schema_version': 1, 'run_id': 'run', 'profile': str(self.profile),
                   'session_id': 'native-session', 'turn_id': 'native-turn', 'api_request_id': 'request',
                   'tool_call_id': 'load-long', 'tool_name': 'skill_view', 'skill_id': 'demo',
                   'skill_sha256': request['skill_sha256'],
                   'content_sha256': hermes_worker.sha(expected.encode()), 'status': 'ok',
                   'success': True, 'exact_content': True, 'returned_name': 'demo'}
        receipt['receipt_sha256'] = hermes_worker.sha(json.dumps(
            receipt, sort_keys=True, separators=(',', ':')).encode())
        evidence = hermes_runner.natural_skill_load([use, result], request, [receipt],
            session_id='native-session', turn_id='native-turn', request_ids=['request'], profile=self.profile)
        self.assertEqual(evidence['status'], 'loaded')

    def test_native_events_project_tool_and_result(self):
        native, parts = hermes_runner.native_events([
            {'type': 'system', 'subtype': 'init'},
            {'type': 'tool_use', 'name': 'write_file', 'input': {'path': 'outputs/a'}},
            {'type': 'tool_result', 'name': 'write_file', 'output': 'done'},
            {'type': 'result', 'session_id': 'native-session', 'text': 'Finished', 'exit_code': 0},
        ])
        self.assertEqual(native['session_id'], 'native-session')
        self.assertEqual(parts[0]['state']['status'], 'completed')
        self.assertEqual(parts[1]['text'], 'Finished')
        with self.assertRaises(ValueError):
            hermes_runner.native_events([{'type': 'system', 'subtype': 'init'}])

    def test_optimizer_response_must_match_strict_schema(self):
        schema = {'type': 'object', 'additionalProperties': False,
                  'required': ['rationale', 'changes'],
                  'properties': {'rationale': {'type': 'string'},
                                 'changes': {'type': 'array', 'maxItems': 8, 'items': {
                                     'type': 'object', 'additionalProperties': False,
                                     'required': ['path', 'content'],
                                     'properties': {'path': {'type': 'string'},
                                                    'content': {'type': 'string'}}}}}}
        valid = '{"rationale":"Fix typo","changes":[]}'
        self.assertEqual(hermes_runner.require_structured_output(valid, schema),
                         {'rationale': 'Fix typo', 'changes': []})
        invalid = [
            '```json\n' + valid + '\n```',
            '{"rationale":"Fix typo","changes":[],"extra":true}',
            '{"rationale":"Fix typo","changes":[{"path":"x","content":1}]}',
            '{"rationale":"Fix typo","changes":' + json.dumps([
                {'path': 'x', 'content': 'y'}] * 9) + '}',
        ]
        for response in invalid:
            with self.subTest(response=response[:40]), self.assertRaises(ValueError):
                hermes_runner.require_structured_output(response, schema)

    def test_revision_review_schema_enforces_string_verdict_enums(self):
        from scripts.learning_revision_review import REVIEW_SCHEMA

        valid = {'verdict': 'approve', 'summary': 'Scoped change is justified.',
                 'coverage': [{'change_id': 'change-1', 'verdict': 'approve',
                               'source_anchor': 'before', 'candidate_anchor': 'after',
                               'rationale': 'The change preserves the requirement.'}]}
        self.assertEqual(hermes_runner.require_structured_output(json.dumps(valid), REVIEW_SCHEMA), valid)
        invalid_values = [
            {**valid, 'verdict': 'maybe'},
            {**valid, 'coverage': [{**valid['coverage'][0], 'verdict': 'maybe'}]},
        ]
        for value in invalid_values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                hermes_runner.require_structured_output(json.dumps(value), REVIEW_SCHEMA)

        for enum in ([], ['approve', 'approve'], ['approve', 1]):
            with self.subTest(enum=enum), self.assertRaisesRegex(ValueError, 'Invalid string enum schema'):
                hermes_runner.validate_output_schema('approve', {'type': 'string', 'enum': enum})
        with self.assertRaisesRegex(ValueError, 'Unsupported output schema'):
            hermes_runner.validate_output_schema(1, {'type': 'integer', 'enum': [1]})

    def test_corrupted_and_nonregular_artifacts(self):
        (path := self.root / 'actions.csv').write_text('before')
        first = hermes_runner.regular_artifacts(self.root)
        path.write_text('after')
        self.assertNotEqual(first, hermes_runner.regular_artifacts(self.root))
        (self.root / 'escape').symlink_to(path)
        with self.assertRaises(ValueError):
            hermes_runner.regular_artifacts(self.root)

    def save_run(self, path, proof, request, before, metadata=None):
        output = path / 'outputs'
        output.mkdir(parents=True)
        (artifact := output / 'actions.csv').write_text('fixture')
        (answer := path / 'response.txt').write_text('done')
        (output / '_response.txt').write_text(answer.read_text())
        (path / 'events.jsonl').write_text(
            '{"type":"system","subtype":"init"}\n{"type":"result","session_id":"native-session","exit_code":0}\n')
        documents = {'request.json': request, 'hermes-requests.json': [before, self.after],
                     'hermes-proof.json': {**proof, 'run_id': 'run', 'session_id': 'native-session',
                                           'profile': str(self.profile), 'outputs': {'actions.csv': digest(artifact)},
                                           'sandbox': {'read_input': 0, 'write_output': 0, 'deny_input_write': 1,
                                                       'deny_host_read': 1, 'deny_network': 1}},
                     **(metadata or {})}
        for name, value in documents.items():
            write_json(path / name, value)
        return {**request, 'session_id': 'native-session', 'turn_id': 'native-turn',
                'profile_home': str(self.profile), 'evidence_hashes': {
                    name: digest(path / name) for name in (*documents, 'events.jsonl', 'response.txt')}}

    def test_saved_respondent_summary_must_match_the_native_receipts(self):
        path = self.root / 'run'
        run = self.save_run(path, {**self.check(), 'schema_version': 1}, self.request, self.before)
        with self.assertRaises(ValueError):
            hermes_runner.verify_saved_run(path, dict(run, response_models=['other']))
        with self.assertRaises(ValueError):
            hermes_runner.verify_saved_run(path, dict(run, partial_response_models=True))
        self.assertEqual(hermes_runner.verify_saved_run(path, run)['response_models'], ['example-served'])

    def test_new_run_must_report_partial_evidence_even_if_old_runs_did_not(self):
        path = self.root / 'run'
        rows = [self.before, self.after, dict(self.before, api_request_id='two'),
                dict(self.after, api_request_id='two', response_model=None)]
        proof = hermes_runner.check_requests(rows, self.request, 'native-session', self.profile, block=None)
        run = self.save_run(path, {**proof, 'schema_version': 1}, self.request, self.before,
                            metadata={'hermes-requests.json': rows})
        run['response_models'] = proof['response_models']
        self.assertEqual(hermes_runner.verify_saved_run(path, run)['response_models'], ['example-served'])
        with self.assertRaises(ValueError):
            hermes_runner.verify_saved_run(path, run, fresh=True)
        run.update(hermes_runner.response_model_fields(rows, proof))
        self.assertEqual(hermes_runner.verify_saved_run(path, run, fresh=True)['response_models'], ['example-served'])

    def test_saved_run_binds_copied_artifact_and_profile(self):
        path = self.root / 'run'
        run = self.save_run(path, {**self.check(), 'schema_version': 1}, self.request, self.before)
        self.assertEqual(hermes_runner.verify_saved_run(path, run)['catalog'], [])
        with self.assertRaises(ValueError):
            hermes_runner.verify_saved_run(path, {**run, 'profile_home': '/other'})
        (path / 'outputs/actions.csv').write_text('modified')
        with self.assertRaises(ValueError):
            hermes_runner.verify_saved_run(path, run)

    def test_candidate_workspace_is_portable_across_proof_schemas(self):
        original = self.root / 'workspace'
        skill = original / 'snapshots/demo'
        skill.mkdir(parents=True)
        body = '---\nname: demo\ndescription: Test portable evidence.\n---\n\nRead and report.\n'
        (skill / 'SKILL.md').write_text(body)
        staged = self.root / 'scratch/demo'
        shutil.copytree(skill, staged)
        markdown = staged / 'SKILL.md'
        self.request.update(harness='hermes', mode='quality', attach_skill=True, skill_id='demo',
                            skill_path=str(markdown), skill_sha256=digest(markdown))
        block = hermes_worker.sha(hermes_worker.native_block(self.request).encode())
        before = {**self.before, 'catalog': ['demo'], 'block_sha256': block, 'skill_sha256': digest(markdown)}
        profile = {'controlled': True}
        environment = {'server_version': 'test', 'candidate': {'id': 'demo', 'path': str(markdown)},
                       'background': False, 'plugins': ['skillcraft_eval'], 'configuration_fingerprint': 'test',
                       'controlled': True}
        metadata = {'profile.json': profile, 'profile-source.json': None, 'environment.json': environment,
                    'messages.json': []}
        proof = self.check(before=before, block=block)
        rubric = {'prompt': 'Make a file.', 'expectations': ['Actions saved'],
                  'checks': [{'text': 'Actions saved', 'type': 'equals', 'file': 'actions.csv', 'value': 'fixture'}]}
        for schema in (1, 2):
            request = self.request if schema == 1 else {**self.request, 'preload_block_sha256': block}
            folder = original / f'run-{schema}'
            run = self.save_run(folder, {**proof, 'schema_version': schema}, request, before, metadata)
            run.update(profile=profile, environment=environment, runner_hash=runner_hash('hermes'),
                       status='completed', attached=True, installed_hash=skill_hash(skill))
            write_json(folder / 'run.json', run)
            self.assertEqual(grade_run(folder, rubric, harness='hermes')['status'], 'completed')
        shutil.rmtree(staged.parent)
        workspace = original.rename(self.root / 'moved')
        for schema in (1, 2):
            with self.subTest(schema=schema):
                folder = workspace / f'run-{schema}'
                run = read_json(folder / 'run.json')
                self.assertEqual(hermes_runner.verify_saved_run(folder, run)['block_sha256'], block)
                check = assess(workspace / 'snapshots/demo', folder, harness='hermes')
                self.assertEqual(check['hermes']['status'], 'PASS', check['hermes'])
                self.assertEqual(read_grading(folder)[0]['summary']['passed'], 1)

        folder = workspace / 'run-2'
        run = read_json(folder / 'run.json')
        write_json(folder / 'request.json', {**self.request, 'preload_block_sha256': '0' * 64})
        run['evidence_hashes']['request.json'] = digest(folder / 'request.json')
        with self.assertRaisesRegex(ValueError, 'Invalid native request receipt'):
            hermes_runner.verify_saved_run(folder, run)
        with self.assertRaisesRegex(ValueError, 'changed/different execution evidence'):
            read_grading(folder)

    def test_private_run_rejects_unsafe_and_symlink_ancestors(self):
        unsafe = self.root / 'shared'
        unsafe.mkdir()
        unsafe.chmod(0o777)
        with self.assertRaisesRegex(ValueError, 'Unsafe Hermes directory'):
            hermes_runner.create_run_directory(unsafe / 'nested')
        self.assertFalse((unsafe / 'nested').exists())

        alias = self.root / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'Unsafe Hermes directory'):
            hermes_runner.create_run_directory(alias / 'nested')
        foreign = self.root / 'foreign'
        foreign.mkdir()
        lstat = Path.lstat

        def foreign_owner(path):
            info = lstat(path)
            if path == foreign:
                return SimpleNamespace(st_mode=info.st_mode, st_uid=os.geteuid() + 1)
            return info

        from unittest.mock import patch
        with patch.object(Path, 'lstat', foreign_owner):
            with self.assertRaisesRegex(ValueError, 'Unsafe Hermes directory'):
                hermes_runner.create_run_directory(foreign / 'nested')
        self.assertFalse((foreign / 'nested').exists())

        shared = self.root / 'sticky'
        shared.mkdir()
        shared.chmod(0o1777)
        run = hermes_runner.create_run_directory(shared)
        for folder in (run, run.parent):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertEqual(folder.stat().st_uid, os.geteuid())
        self.assertEqual(run.parent.parent, shared)

    def test_profile_auth_is_private_before_atomic_publish(self):
        from unittest.mock import patch
        home = self.profile
        home.mkdir(mode=0o700)
        unrelated = self.root / 'unrelated'
        unrelated.write_text('unrelated')
        destination = home / 'auth.json'
        destination.symlink_to(unrelated)
        replace = os.replace

        def check_mode(source, target):
            self.assertEqual(Path(source).parent, home)
            self.assertEqual(stat.S_IMODE(Path(source).stat().st_mode), 0o600)
            self.assertTrue(destination.is_symlink())
            replace(source, target)

        with patch.object(os, 'replace', side_effect=check_mode) as publish:
            hermes_runner.write_profile_auth(home, {'test': 'synthetic'})
        publish.assert_called_once()
        self.assertEqual(unrelated.read_text(), 'unrelated')
        self.assertFalse(destination.is_symlink())
        self.assertEqual(read_json(destination), {'test': 'synthetic'})
        self.assertEqual(list(home.iterdir()), [destination])

    def test_profile_copies_only_selected_model_settings_and_auth(self):
        source = self.root / 'source'
        source.mkdir()
        self.profile.mkdir(mode=0o700)
        write_json(source / 'config.yaml', {'agent': {'reasoning_effort': 'medium', 'max_turns': 100},
                                            'plugins': {'enabled': ['other']}})
        write_json(source / 'auth.json', {'version': 1, 'providers': {
            'openai-codex': {'token': 'test-codex'}, 'other': {'token': 'test-other'}}})
        args, model = hermes_runner.provider_config(source, self.profile, 'openai-codex')
        self.assertEqual(args, [])
        self.assertEqual(model, {'reasoning_effort': 'medium'})
        isolated = read_json(self.profile / 'auth.json')
        self.assertEqual(isolated, {'version': 1, 'active_provider': 'openai-codex',
                                    'providers': {'openai-codex': {'token': 'test-codex'}}})

    def test_trigger_profile_preserves_catalog_width_without_importing_other_skills_settings(self):
        from unittest.mock import patch

        self.profile.mkdir(mode=0o700)
        config = self.profile / 'config.yaml'
        with patch.dict(os.environ, {'SKILLCRAFT_HERMES_HOME': str(self.profile)}):
            self.assertEqual(hermes_runner.trigger_profile_settings(), {'catalog': {}, 'model': {}})
            for width, expected in [(300, {'index_desc_limit': 300}), (' 256 ', {'index_desc_limit': 256}),
                                    (None, {}), (True, {}), ('invalid', {})]:
                with self.subTest(width=width):
                    write_json(config, {'skills': {'index_desc_limit': width, 'auto_load': ['other'],
                                                   'inline_shell': True},
                                        'agent': {'reasoning_effort': 'medium', 'max_turns': 100}})
                    self.assertEqual(hermes_runner.trigger_profile_settings(),
                                     {'catalog': expected, 'model': {'reasoning_effort': 'medium'}})

    def test_version_probe_retries_once_on_timeout_within_budget(self):
        from unittest.mock import patch

        command = ['hermes', '--version']
        failure = subprocess.TimeoutExpired(command, 30)
        completed = (0, 'Hermes Agent v0.23.5', '')
        with (patch.object(hermes_runner, 'invoke', side_effect=[failure, completed]) as invoke,
              patch.object(hermes_runner.time, 'monotonic', side_effect=[100, 133])):
            self.assertEqual(completed, hermes_runner.invoke_version('hermes', self.root, {}, 60))
        self.assertEqual([30, 27], [call.args[-1] for call in invoke.call_args_list])
        self.assertTrue(all(call.args[0] == command for call in invoke.call_args_list))

        for timeout, elapsed, attempts in ((60, 30, 2), (25, 25, 1)):
            with (self.subTest(timeout=timeout),
                  patch.object(hermes_runner, 'invoke', side_effect=failure) as invoke,
                  patch.object(hermes_runner.time, 'monotonic', side_effect=[100, 100 + elapsed])):
                with self.assertRaises(subprocess.TimeoutExpired):
                    hermes_runner.invoke_version('hermes', self.root, {}, timeout)
                self.assertEqual(attempts, invoke.call_count)

    def test_chat_reconnects_only_before_native_session_or_provider_request(self):
        from unittest.mock import patch

        self.profile.mkdir()
        command = ['hermes', 'chat']
        init = {'type': 'system', 'subtype': 'init', 'session_id': ''}
        result = {'type': 'result', 'session_id': '', 'exit_code': 1, 'tokens': {'total': 0},
                  'error': 'Gateway connection failed; no local fallback'}

        def stream(final):
            return '\n'.join(map(json.dumps, (init, final))) + '\n'

        initial = (1, stream(result), '')
        completed = (0, 'completed', '')
        with (patch.object(hermes_runner, 'invoke', side_effect=[initial, completed]) as invoke,
              patch.object(hermes_runner.time, 'monotonic', side_effect=[20, 25])):
            run = hermes_runner.invoke_chat(command, self.root, {}, 60, self.root, self.profile)
        self.assertEqual(completed, run)
        self.assertEqual(55, invoke.call_args.args[-1])
        self.assertEqual(initial[1], (self.root / 'gateway-startup-failure.jsonl').read_text())

        for final in ({**result, 'session_id': 'native-session'}, {**result, 'tokens': {'total': 1}}):
            failure = (1, stream(final), '')
            with patch.object(hermes_runner, 'invoke', return_value=failure) as invoke:
                self.assertEqual(failure, hermes_runner.invoke_chat(
                    command, self.root, {}, 60, self.root, self.profile))
            invoke.assert_called_once()
        (self.profile / 'requests.jsonl').touch()
        with patch.object(hermes_runner, 'invoke', return_value=initial) as invoke:
            self.assertEqual(initial, hermes_runner.invoke_chat(
                command, self.root, {}, 60, self.root, self.profile))
        invoke.assert_called_once()

    def test_gateway_reconnect_awaits_a_second_dispatch_grant(self):
        from unittest.mock import patch

        rejected = (1, '\n'.join((
            json.dumps({'type': 'system', 'subtype': 'init', 'session_id': ''}),
            json.dumps({'type': 'result', 'session_id': '', 'exit_code': 1, 'tokens': {'total': 0},
                        'error': 'Gateway connection failed; no local fallback'}),
        )), '')
        for reply in (b'+', b'-', b''):
            with self.subTest(reply=reply), ThreadPoolExecutor() as executor:
                parent, child = socket.socketpair()
                with parent, child, patch.object(hermes_runner, 'invoke', side_effect=[rejected, (0, '', '')]) as invoke:
                    parent.settimeout(5)
                    timing = {}
                    task = executor.submit(hermes_runner.invoke_chat, ['hermes', 'chat'], self.root, {}, 30,
                                           self.root, self.profile, timing=timing, dispatch=child)
                    with parent.makefile('rb') as wire:
                        self.assertEqual(b'?\n', wire.readline(3))
                        invoke.assert_not_called()
                        self.assertNotIn('start_ms', timing)
                        parent.sendall(b'+')
                        self.assertEqual(b'?\n', wire.readline(3))
                        invoke.assert_called_once()
                        granted_at = time.monotonic_ns() // 1_000_000
                        if reply:
                            parent.sendall(reply)
                        else:
                            parent.shutdown(socket.SHUT_WR)
                        if reply == b'+':
                            self.assertEqual((0, '', ''), task.result(timeout=5))
                            self.assertEqual(2, invoke.call_count)
                            self.assertGreaterEqual(timing['start_ms'], granted_at)
                        else:
                            with self.assertRaises(DispatchDenied):
                                task.result(timeout=5)
                            invoke.assert_called_once()
                            self.assertTrue(timing['no_dispatch'])

        with (patch.object(hermes_runner, 'invoke', side_effect=[rejected, (0, '', '')]) as invoke,
              patch.object(hermes_runner, 'wait_for_dispatch', side_effect=[40, 20]) as admit,
              patch.object(hermes_runner.time, 'monotonic', side_effect=[100, 145])):
            dispatch = object()
            self.assertEqual((0, '', ''), hermes_runner.invoke_chat(['hermes', 'chat'], self.root, {}, 30,
                                                                  self.root, self.profile, dispatch=dispatch))
        self.assertEqual([(dispatch,), (dispatch,)], [call.args for call in admit.call_args_list])
        self.assertEqual([30, 25], [call.args[-1] for call in invoke.call_args_list])

    def test_child_timeout_and_cancel(self):
        from unittest.mock import patch
        launcher = [sys.executable, '-c', 'import time; print("started", flush=True); time.sleep(60)']
        with self.assertRaises(subprocess.TimeoutExpired) as failure:
            hermes_runner.invoke(launcher, self.root, {}, 1)
        self.assertEqual(failure.exception.stdout, 'started\n')
        with (patch.object(subprocess, 'Popen') as launch,
              patch.object(hermes_worker, 'stop_process') as stop):
            launch.return_value.wait.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                hermes_runner.invoke(launcher, self.root, {}, 10)
            stop.assert_called_once_with(launch.return_value)

    def test_cli_exit_does_not_wait_for_a_detached_child_holding_output(self):
        script = ('import subprocess, sys; '
                  'subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"], '
                  'start_new_session=True); print("completed CLI", flush=True)')
        self.assertEqual((0, 'completed CLI\n', ''),
                         hermes_runner.invoke([sys.executable, '-c', script], self.root, {}, 1))

    def test_trigger_request_leaves_skill_selection_to_hermes(self):
        from unittest.mock import patch
        from scripts.runtime import run_model

        skill = self.root / 'briefing'
        skill.mkdir()
        (skill / 'SKILL.md').write_text(
            '---\nname: briefing\ndescription: Write a briefing from supplied meeting notes.\n---\nReview the notes.\n',
            encoding='utf-8')
        for mode in ('trigger', 'quality'):
            with self.subTest(mode=mode), patch.dict(os.environ, {'SKILLCRAFT_TEMP': str(self.root)}):
                output = self.root / mode
                with (patch('scripts.runtime.subprocess.Popen', side_effect=RuntimeError('stop before model')),
                      self.assertRaisesRegex(RuntimeError, 'stop before model')):
                    run_model('What is a briefing?', output, 'openai-codex:example',
                              mode=mode, skill=skill, attach=mode == 'quality', harness='hermes')
                instructions = read_json(output / 'request.json')['instructions']
                self.assertIn('Write requested deliverables under outputs/.', instructions)
                self.assertEqual('using the available tools and skills' in instructions, mode == 'quality')

    def test_gateway_stop_race_requires_release_of_owned_runtime_lock(self):
        from unittest.mock import patch

        write_json(self.profile / 'gateway.pid', {'hermes_home': str(self.profile), 'pid': 123})
        with (patch.object(hermes_runner, 'gateway_lock_active', side_effect=[True, False]),
              patch.object(hermes_runner, 'invoke', return_value=(1, '', 'already exiting')) as stop,
              patch.object(hermes_runner.time, 'sleep')):
            hermes_runner.stop_private_gateway('hermes', self.root, {}, self.profile)
        stop.assert_called_once_with(['hermes', 'gateway', 'stop'], self.root, {}, 20)

    def test_gateway_stop_can_use_held_lock_record_without_pid_file(self):
        from unittest.mock import patch

        write_json(self.profile / 'gateway.lock', {'hermes_home': str(self.profile), 'pid': 123})
        with (patch.object(hermes_runner, 'gateway_lock_active', side_effect=[True, True, False]),
              patch.object(hermes_runner, 'invoke', return_value=(0, '', '')) as stop,
              patch.object(hermes_runner.time, 'sleep')):
            hermes_runner.stop_private_gateway('hermes', self.root, {}, self.profile)
        stop.assert_called_once_with(['hermes', 'gateway', 'stop'], self.root, {}, 20)

    def test_active_gateway_preserves_original_failure_and_removes_auth(self):
        from unittest.mock import patch

        with patch.object(hermes_runner, 'gateway_lock_active', return_value=True):
            with self.assertRaisesRegex(ValueError, 'native turn failed') as failure:
                with hermes_runner.private_profile(self.root) as private:
                    (private / 'profile').mkdir()
                    (private / 'profile' / 'auth.json').write_text('synthetic credential')
                    raise ValueError('native turn failed')
        self.assertTrue(private.is_dir())
        self.assertFalse((private / 'profile' / 'auth.json').exists())
        self.assertIn(str(private), failure.exception.__notes__[0])

    def test_private_gateway_never_stops_a_different_profile(self):
        from unittest.mock import patch

        write_json(self.profile / 'gateway.pid', {'hermes_home': str(self.root / 'different'), 'pid': 123})
        with (patch.object(hermes_runner, 'gateway_lock_active', return_value=True),
              patch.object(hermes_runner, 'invoke') as stop):
            with self.assertRaisesRegex(ValueError, 'identity does not match'):
                hermes_runner.stop_private_gateway('hermes', self.root, {}, self.profile)
        stop.assert_not_called()

if __name__ == '__main__':
    unittest.main()
