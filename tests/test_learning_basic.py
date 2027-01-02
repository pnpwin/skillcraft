import json
import io
import re
from contextlib import nullcontext, redirect_stdout
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_batch, learning_curator, learning_reflection
from scripts.learning_automation import parse_automation
from scripts.learning_candidates import load_candidate, rollback_candidate
from scripts.learning_observations import save_completed_turn, save_protected_cases, write_observation
from scripts.learning_publications import publication_window_ms
from scripts.learning_worker import work
from scripts.utils import frontmatter, parse_frontmatter, tree_hash


class BasicPublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = tmp / 'home'
        self.project = self.home / 'project'
        self.project.mkdir(parents=True)
        (self.project / '.git').mkdir()
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.run_model = self.enterContext(patch('scripts.runtime.run_model', side_effect=self.reflect))
        self.review_model = self.enterContext(patch('scripts.learning_worker.run_model', side_effect=self.approve_review))
        self.approved_runner = self.enterContext(
            patch('scripts.learning_worker.approved_runner', return_value=nullcontext()))
        self.evaluate = self.enterContext(patch('scripts.learning_candidates.verify_candidate',
                                               side_effect=AssertionError('Unexpected A/B')))
        self.test_execution = self.enterContext(
            patch('scripts.learning_promotion._run_isolated_tests',
                  side_effect=AssertionError('Candidate scripts must not execute during publication.')))
        self.catalog = self.enterContext(patch('scripts.learning_candidates.native_catalog_probe',
                                              return_value=self.native_probe))
        self.target_name = 'meeting-actions'
        self.suffix = 'preserve the owner label'
        self.old_line = 'List each action.'
        self.revision = False
        self.draft_counter = 0

    def enroll(self, root, harness='codex'):
        model = {'codex': 'fixture-model', 'opencode': 'test/model', 'hermes': 'test:model'}[harness]
        profile = Path.home() / '.hermes' if harness == 'hermes' else None
        learning.enroll_automatic_policy(root, harness, model, hermes_home=profile)
        return learning.config_for(root)

    def change_policy(self, root, **changes):
        config_path = root / learning.CONFIG
        policy = json.loads(config_path.read_text(encoding='utf-8'))
        policy['automation'].update(changes)
        config_path.write_text(json.dumps(policy), encoding='utf-8')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(0, learning.main(['enable', str(root)]))
        return learning.config_for(root)

    def add_lesson(self, config, index=1, *, topic=None, bound=None, feedback=None):
        with learning.connection(config) as db:
            return write_observation(
                db, next(iter(config['automation']['harnesses'])), 'chat', f'turn-{index}', f'review-{index}',
                'correction', topic or self.target_name, f'case-{index}', bindings=bound,
                excerpt=feedback or 'How to do it: always preserve the owner label for every action.',
                details={'prompt': 'Create an action list for these meeting notes.',
                         'answer': 'The action list is ready.', 'review_turn': f'review-{index}'})

    def reflect(self, prompt, output, model, **kwargs):
        evidence = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])[0]['turns']
        text = ('---\nname: meeting-actions\ndescription: Create action lists from meeting notes.\n---\n\n'
                f'For every action, {self.suffix}.\n')
        proposal = {'decision': 'draft', 'reason': 'The user taught a recurring requirement.',
                    'rule': f'Always {self.suffix} for every action.', 'applies_when': 'When creating the meeting action list.',
                    'source_ids': [evidence[0]['id']], 'matches': [self.target_name] if self.revision else [],
                    'name': '' if self.revision else self.target_name, 'skill_md': '' if self.revision else text,
                    'old_text': self.old_line if self.revision else '',
                    'new_text': f'For every action, {self.suffix}.' if self.revision else ''}
        output.mkdir(parents=True, exist_ok=True)
        (output / 'response.txt').write_text(json.dumps(proposal), encoding='utf-8')
        return {'status': 'completed'}

    @staticmethod
    def native_probe(target, *, harness):
        return {'harness': harness, 'path': str(target), 'hash': tree_hash(target), 'enabled': True}

    def approve_review(self, prompt, output, model, **kwargs):
        self.assertTrue(kwargs['text_only'])
        request = json.loads(prompt.split('\n', 1)[1])
        proposal = {'verdict': 'approve', 'summary': 'The complete new package implements the rule.',
                    'coverage': [
                        {**{key: change[key] for key in ('change_id', 'source_anchor', 'candidate_anchor')},
                         'verdict': 'approve', 'rationale': 'The addition implements the supplied rule.'}
                        for change in request['changes']
                    ]}
        output.mkdir(parents=True, exist_ok=True)
        (output / 'response.txt').write_text(json.dumps(proposal))
        return {'status': 'completed'}

    def test_new_policy_improves_by_default_and_old_policy_requires_ab(self):
        config = self.enroll(self.project)
        self.assertEqual('all', config['selection'])
        for name in ('improve', 'reflect', 'create', 'auto_apply'):
            self.assertIs(config['automation'][name], True)
        self.assertIs(config['automation']['ab_before_apply'], False)
        self.assertIs(parse_automation({'automation': {'improve': False}})['ab_before_apply'], True)
        with self.assertRaisesRegex(ValueError, 'existing Learning policy'):
            self.enroll(self.project)
        original = {'fingerprint': 'same-policy', 'automation': {'reflect': True}}
        strict = {**original, 'automation': {'reflect': True, 'ab_before_apply': True}}
        basic = {**original, 'automation': {'reflect': True, 'ab_before_apply': False}}
        self.assertEqual(learning_batch._scope_hash(original), learning_batch._scope_hash(strict))
        self.assertNotEqual(learning_batch._scope_hash(original), learning_batch._scope_hash(basic))
        with_defaults = {**strict, 'automation': {**strict['automation'], 'new_skill': {'timeout': 360}}}
        self.assertEqual(learning_batch._scope_hash(original), learning_batch._scope_hash(with_defaults))

    def test_builtin_scope_publishes_a_new_skill_without_enable_or_ab(self):
        enrollment = learning.native_inventory(self.project, 'codex', 'fixture-model', include_home=True)
        self.assertTrue(enrollment['managed_defaults'])
        self.assertFalse((self.project / learning.CONFIG).exists())
        config = learning.config_for(self.project)
        self.add_lesson(config)
        reports = work(config)
        result = reports['learning']['items'][0]['result']['candidate']
        self.assertTrue(all(item.get('ab_calls') == 0 for item in reports['periodic_review']['items']))
        self.assertEqual(result['status'], 'applied_checked')
        self.assertEqual(result['ab'], 'skipped')
        installed = Path(result['candidate']['target_path']) / 'SKILL.md'
        self.assertIn('always preserve the owner label for every action.', installed.read_text())
        self.assertTrue(result['candidate']['catalog']['verified'])
        record, _ = load_candidate(state_dir=config['state'], candidate_id=result['candidate']['id'])
        event = record['publication']
        self.assertEqual(publication_window_ms(record),
                         (int(event['created_at'] * 1000), int(event['confirmed_at'] * 1000)))
        self.assertEqual(event['origin'], 'early')
        publication, = learning_curator._candidate_provenance(config['root'], config['state'])
        self.assertEqual(publication['automatic_confirmed_ms'], int(event['confirmed_at'] * 1000))
        self.assertTrue(publication['snapshot_verified'])
        self.review_model.assert_called_once()
        self.evaluate.assert_not_called()
        self.test_execution.assert_not_called()

    def run_repeated_archive_revision(self, *, withdrawn=False, protected_later=False, binding_changes=False,
                                      binding_lost_after_staging=False, excluded_after_staging=False):
        from datetime import timedelta

        from scripts.history_sources import HistorySource
        from scripts.learning_history import _history_binding_map, import_history

        self.revision = True
        skill = self.project / '.agents' / 'skills' / self.target_name
        skill.mkdir(parents=True)
        markdown = skill / 'SKILL.md'
        original = ('---\nname: meeting-actions\ndescription: Create action lists from meeting notes.\n---\n\n'
                    'List each action.\n')
        markdown.write_text(original, encoding='utf-8')
        (self.home / '.codex').mkdir()
        config = self.enroll(self.project)
        instruction = 'For future sessions, always also preserve source dates and include owner labels.'
        owner_input = 'Remember: ' + instruction
        turn_ids = ('native-1', 'native-2')
        version = tree_hash(skill)
        current = learning_batch._utc()
        protected = False
        stale = False
        with learning.connection(config) as db:
            learning_batch._ensure_schema(db)
            db.execute('INSERT INTO learning_automation_schedule(id,next_due_at,last_started_at,updated_at) '
                       'VALUES(1,?,?,?)', (learning_batch._stamp(current + timedelta(days=7)),
                                           learning_batch._stamp(current), learning_batch._stamp(current)))
            for turn_id in turn_ids:
                row = db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                                 "VALUES('codex','native-session',?,'assistant',?)",
                                 (turn_id, json.dumps({self.target_name: version})))
                db.execute('INSERT INTO history_message_profiles VALUES(?,?)',
                           (row.lastrowid, HistorySource('codex', self.home / '.codex').identity))

        def native_history(_project, _sessions, _settings, *, turn_ids, scope_check, include_owner_input=False):
            scope_check(self.project)
            nonlocal protected
            turns = [{'id': turn_id, 'user': owner_input, 'assistant': 'I preserved the source dates.'}
                     for turn_id in turn_ids]
            session = {'session': 'native-session', 'turns': turns}
            if include_owner_input:
                protected = protected_later
                inputs = [{'turn': item['id'], 'text': item['user']} for item in turns]
                if withdrawn:
                    inputs.append({'turn': 'later', 'text': 'I withdraw the rule about preserving source dates.'})
                session['owner_inputs'] = inputs
            return [session]

        def extract(_config, evidence, _attempt):
            nonlocal stale
            stale = binding_changes
            return [{'rule': instruction, 'applies_when': 'Creating action lists.', 'reason': 'Repeated teaching.',
                     'evidence': [{'source_id': item['id'], 'request_quote': item['request'],
                                   'outcome_quote': item['outcome']} for item in evidence]}]

        def propose(prompt, output, model, **kwargs):
            nonlocal stale
            result = self.reflect(prompt, output, model, **kwargs)
            material = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])[0]
            response = output / 'response.txt'
            proposal = json.loads(response.read_text(encoding='utf-8'))
            proposal.update(rule=instruction, source_ids=[item['id'] for item in material['turns']])
            response.write_text(json.dumps(proposal), encoding='utf-8')
            stale = binding_lost_after_staging
            return result

        def binding(db, session, turn, harness, **kwargs):
            if stale:
                return None if binding_lost_after_staging else {'another-skill': 'b' * 64}
            return _history_binding_map(db, session, turn, harness, **kwargs)

        def holdout(_config, _db):
            return [{'id': 'new-protected-case', 'prompt': owner_input}] if protected else []

        evaluate = learning_reflection.evaluate

        def verify(config, *args, **kwargs):
            if excluded_after_staging:
                config = {**config, 'excluded_skills': [self.target_name]}
            return evaluate(config, *args, **kwargs)

        with (patch('scripts.codex_history.read_codex_history', side_effect=native_history) as native,
              patch('scripts.learning_history._history_binding_map', side_effect=binding),
              patch('scripts.learning_history._holdout_cases', side_effect=holdout),
              patch('scripts.learning_history_repeated.review_repeated', side_effect=extract),
              patch('scripts.learning_reflection.evaluate', side_effect=verify),
              patch('scripts.runtime.run_model', side_effect=propose) as optimizer):
            report = import_history(self.project, ['native-session'], turn_ids=turn_ids, reflect_repeated=True)
            if binding_changes:
                blocked, = report['lesson_links'][0]['outcome']['items']
                self.assertIn('lost its native skill binding', blocked['reason'])
                self.assertEqual(original, markdown.read_text(encoding='utf-8'))
                optimizer.assert_not_called()
                stale = False
                resumed = import_history(self.project, ['native-session'], turn_ids=turn_ids, reflect_repeated=True)
                self.assertEqual('already_reflected', resumed['status'])
                self.assertEqual(report['lesson_links'][0]['queue_id'], resumed['lesson_links'][0]['queue_id'])
                report = resumed

        result, = report['lesson_links'][0]['outcome']['items']
        self.evaluate.assert_not_called()
        self.test_execution.assert_not_called()
        self.assertIs(config['automation']['ab_before_apply'], False)
        if binding_lost_after_staging or excluded_after_staging:
            self.assertIn('lost its allowed native skill binding before verification', result['reason'])
            self.assertEqual('awaiting_review', result['status'])
            self.assertEqual(original, markdown.read_text(encoding='utf-8'))
            self.review_model.assert_not_called()
            self.assertFalse(any(call.kwargs.get('include_owner_input') for call in native.call_args_list))
            return
        self.assertTrue(any(call.kwargs.get('include_owner_input') for call in native.call_args_list))
        if withdrawn or protected_later:
            reason = 'archived rule unconfirmed' if withdrawn else 'current holdout and exclusions'
            self.assertIn(reason, result['reason'])
            self.assertEqual(original, markdown.read_text(encoding='utf-8'))
        else:
            self.assertEqual('applied_checked', result['status'], result)
            self.assertEqual(original + '\n' + instruction + '\n', markdown.read_text(encoding='utf-8'))

    def test_imported_owner_rule_reopens_exact_profile_and_context_stays_private(self):
        from datetime import timedelta
        from scripts.learning_history import import_history

        readers = {'codex': 'scripts.codex_history.read_codex_history',
                   'opencode': 'scripts.opencode_history.read_opencode_history',
                   'hermes': 'scripts.hermes_session_history.read_hermes_history'}
        instruction = 'For future sessions, always preserve the owner label for each meeting action.'
        cases = [*product(readers, ('context', 'publish', 'withdraw', 'changed')), ('opencode', 'exclude')]
        for name, mode in cases:
            with self.subTest(source=name, mode=mode):
                project = self.home / f'work-{name}-{mode}'
                (project / '.git').mkdir(parents=True)
                profile = self.home / {'codex': '.codex', 'opencode': '.local/share/opencode',
                                       'hermes': '.hermes'}[name]
                profile.mkdir(exist_ok=True, parents=True)
                # A single approved executor processes all three native sources.
                config = self.enroll(project, harness='codex')
                if name == 'hermes':
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(learning.main(['--hermes-home', str(profile), 'enable', str(project)]), 0)
                with learning.connection(config) as db:
                    learning_batch._ensure_schema(db)
                    now = learning_batch._utc()
                    db.execute('INSERT INTO learning_automation_schedule(id,next_due_at,last_started_at,updated_at) '
                               'VALUES(1,?,?,?)', (learning_batch._stamp(now + timedelta(days=1)),
                                                   learning_batch._stamp(now), learning_batch._stamp(now)))
                    self.assertFalse(db.execute('SELECT 1 FROM observations').fetchone())

                def read(root, sessions, settings, *, turn_ids, scope_check, include_owner_input):
                    self.assertEqual((root, sessions, turn_ids), (project, ['native'], ['teach']))
                    if name != 'codex':
                        self.assertEqual(settings['profile'], profile)
                    scope_check(project)
                    request = ('Please keep the owner beside the action in this list.'
                               if mode == 'context' else 'Remember: ' + instruction)
                    answer = 'Different answer.' if include_owner_input and mode == 'changed' else 'I kept the owner.'
                    native = {'session': 'native', 'turns': [
                        {'id': 'first', 'user': 'Please list the meeting actions.', 'assistant': 'An unassigned action.'},
                        {'id': 'teach', 'user': request, 'assistant': answer},
                    ]}
                    if include_owner_input:
                        native['owner_inputs'] = [{'turn': 'teach', 'text': request}]
                        if mode == 'withdraw':
                            native['owner_inputs'].append({'turn': 'later', 'text': 'I withdraw that instruction.'})
                    return [native]

                from contextlib import contextmanager
                from scripts.learning_basic import publish

                def publish_after_stop(config, db, *args, promotion_guard):
                    @contextmanager
                    def late_stop():
                        from scripts.learning_journal import opencode_exclusion

                        # The native stop commits immediately before the final
                        # write lock. It cannot change the DB inside that lock.
                        db.commit()
                        opencode_exclusion(db, config, ('opencode', 'native', 'teach'), None, remember=True)
                        db.commit()
                        with promotion_guard():
                            yield

                    return publish(config, db, *args, promotion_guard=late_stop if mode == 'exclude' else promotion_guard)

                with (patch.dict('os.environ', {'XDG_DATA_HOME': str(self.home / '.local/share')}),
                      patch('scripts.learning_basic.publish', side_effect=publish_after_stop),
                      patch(readers[name], side_effect=read) as native):
                    report = import_history(project, ['native'], source=name, profile=profile, turn_ids=['teach'], run=True)
                    item, = report['results'][0]['items']
                    record, _ = load_candidate(state_dir=config['state'], candidate_id=item['candidate_id'])
                    target = Path(record['target_path'])
                    self.assertEqual(report['receipts'][0]['candidate_id'], record['id'])
                    self.assertEqual(report['receipts'][0]['outcome'], item['status'])
                    self.assertEqual(any(c.kwargs['include_owner_input'] for c in native.call_args_list), mode != 'context')
                    if mode == 'publish':
                        self.assertEqual(item['status'], 'applied_checked')
                        self.assertIn(instruction, (target / 'SKILL.md').read_text())
                    else:
                        self.assertEqual(item['status'], 'awaiting_review', item)
                        self.assertFalse(target.exists())
                    before = self.run_model.call_count
                    replay = import_history(project, ['native'], source=name, profile=profile, turn_ids=['teach'], run=True)
                    if mode == 'exclude':
                        self.assertEqual(replay['skipped'], {'excluded_or_unproven': 1})
                        self.assertEqual(self.run_model.call_count, before)
                        continue
                    self.assertEqual(replay['receipts'], report['receipts'])
                    self.assertEqual(replay['imported'], 0)
                    self.assertEqual(self.run_model.call_count, before)
        self.evaluate.assert_not_called()
        self.test_execution.assert_not_called()

    def test_exact_repeated_owner_rule_updates_enrolled_skill_without_ab(self):
        self.run_repeated_archive_revision()

    def test_withdrawn_repeated_owner_rule_leaves_existing_skill_unchanged(self):
        self.run_repeated_archive_revision(withdrawn=True)

    def test_new_holdout_blocks_repeated_publication_at_write(self):
        self.run_repeated_archive_revision(protected_later=True)

    def test_changed_native_binding_blocks_model_and_can_resume_after_reproof(self):
        self.run_repeated_archive_revision(binding_changes=True)

    def test_lost_native_binding_after_staging_blocks_verification(self):
        self.run_repeated_archive_revision(binding_lost_after_staging=True)

    def test_excluded_native_skill_after_staging_blocks_verification(self):
        self.run_repeated_archive_revision(excluded_after_staging=True)

    def draft_new_skill_with_scripts(self, feedback, scripts=None, *, templates=None, root=None, direct=True):
        self.draft_counter += 1
        draft_number = self.draft_counter
        root = root or self.project
        learning.native_inventory(root, 'codex', 'fixture-model')
        config = learning.config_for(root)
        feedback = f'How to do it: {feedback}'
        self.add_lesson(config, index=draft_number, feedback=feedback)
        if direct:
            with learning.connection(config) as db:
                session = f'chat-{draft_number}'
                turn = f'review-{draft_number}'
                db.execute('INSERT INTO messages(harness,session,turn,role,bindings,excerpt) '
                           "VALUES ('codex',?,?, 'user','{}',?)", (session, turn, feedback))
                save_completed_turn(db, 'codex', session, turn, 'Acknowledged.', {}, [])

        def model(prompt, output, model, **kwargs):
            self.assertTrue(kwargs['text_only'])
            result = self.reflect(prompt, output, model, **kwargs)
            response = output / 'response.txt'
            proposal = json.loads(response.read_text())
            if scripts is not None:
                proposal['script_changes'] = [{'path': path, 'content': content} for path, content in scripts.items()]
            if templates is not None:
                proposal['script_templates'] = templates
            response.write_text(json.dumps(proposal))
            return result

        with patch('scripts.runtime.run_model', side_effect=model) as reflect_calls:
            reports = work(config)
        self.assertEqual(1, reflect_calls.call_count)
        self.evaluate.assert_not_called()
        self.test_execution.assert_not_called()
        learning_report = reports.get('learning', reports)
        result = learning_report['items'][0]['result']
        if result is None:
            return {'status': learning_report.get('status'), 'report': reports}
        return result.get('candidate') or result

    def test_builtin_scope_publishes_arbitrary_script_without_hash_or_extra_approval(self):
        script = '# Keep the user-provided label.\n\ndef label(value):\n    return value\n'
        scripts = {'scripts/label.py': script}
        result = self.draft_new_skill_with_scripts(
            'Always use a helper script to preserve the owner label when formatting each action.', scripts,
        )
        self.assertEqual('applied_checked', result['status'], result)
        self.assertEqual('skipped', result['ab'])
        record = result['candidate']
        target = Path(record['target_path'])
        self.assertEqual(script, (target / 'scripts/label.py').read_text())
        self.assertEqual(['scripts/label.py'], record['lesson']['script_changes'])
        self.assertEqual(tree_hash(target / 'scripts'), record['basic_checks']['script_bundle_sha256'])
        installed_instructions = (target / 'SKILL.md').read_text()
        self.assertIn('Always use a helper script to preserve the owner label when formatting each action.',
                      installed_instructions)
        self.assertNotIn('SHA-256', installed_instructions)
        self.assertEqual('static_review', record['code_verification'])
        self.assertEqual(record['candidate_hash'], tree_hash(target))
        self.assertTrue(record['catalog']['verified'])
        candidate = Path(record['candidate_path']).parent
        self.assertEqual(1, len(list(candidate.glob('creation-reviews/*/review/response.txt'))))
        self.review_model.assert_called_once()
        self.evaluate.assert_not_called()

    def test_maximum_eight_script_files_are_accepted_and_nine_are_blocked(self):
        scripts = {f'scripts/field-{index}.py': f'FIELD = "field-{index}"\n' for index in range(4)}
        templates = [
            {'path': f'scripts/normalize-{index}.py', 'template': 'normalize-text',
             'parameters': ['strip', 'lower']}
            for index in range(4)
        ]
        result = self.draft_new_skill_with_scripts(
            'Preserve the owner labels by using the supplied deterministic helpers.', scripts, templates=templates)
        self.assertEqual('applied_checked', result['status'], result)
        self.assertEqual('skipped', result['ab'])
        target = Path(result['candidate']['target_path'])
        self.assertEqual(8, len(list((target / 'scripts').glob('*.py'))))
        self.assertEqual('static_review', result['candidate']['code_verification'])
        self.review_model.assert_called_once()
        blocked_root = self.home / 'over-limit-project'
        blocked_root.mkdir()
        (blocked_root / '.git').mkdir()
        too_many = {**scripts, 'scripts/field-4.py': 'FIELD = "field-4"\n'}
        blocked = self.draft_new_skill_with_scripts(
            'Preserve the owner labels by using the supplied deterministic helpers.', too_many,
            templates=templates, root=blocked_root)
        self.assertEqual('blocked', blocked['status'], blocked)
        self.assertFalse((blocked_root / '.agents/skills' / self.target_name).exists())
        self.catalog.assert_called_once()

    def test_trusted_template_renders_exact_bytes_in_home_and_project_scope(self):
        for scope in ('home', 'project'):
            with self.subTest(scope=scope):
                selected_home = self.home / f'template-{scope}'
                selected_home.mkdir()
                root = selected_home if scope == 'home' else selected_home / 'project'
                root.mkdir(exist_ok=True)
                if scope == 'project':
                    (root / '.git').mkdir()
                template = {'path': 'scripts/normalize.py', 'template': 'normalize-text',
                            'parameters': ['strip', 'lower']}
                result = self.draft_new_skill_with_scripts(
                    'Always preserve the owner label for every action. Normalize incoming text consistently '
                    'before comparing owner labels.',
                    templates=[template], root=root)
                self.assertEqual('applied_checked', result['status'], result)
                self.assertEqual('skipped', result['ab'])
                target = Path(result['candidate']['target_path'])
                script = target / template['path']
                self.assertTrue(script.is_file())
                self.assertEqual(
                    b'import sys\n\ntext = sys.stdin.read()\ntext = text.strip()\ntext = text.lower()\n'
                    b'sys.stdout.write(text)\n', script.read_bytes())
                record, snapshot = load_candidate(candidate_id=result['candidate_id'],
                                                  state_dir=learning.config_for(root)['state'])
                self.assertEqual([template], record['lesson']['script_templates'])
                self.assertEqual(script.read_bytes(), (snapshot / template['path']).read_bytes())
                self.assertEqual('static_review', record['code_verification'])
                self.assertEqual('skipped', result['ab'])
        self.evaluate.assert_not_called()

    def test_restricted_default_editable_blocks_script_outside_enrolled_scope(self):
        for allowed in (True, False):
            with self.subTest(allowed=allowed):
                root = self.project if allowed else self.project / 'restricted'
                root.mkdir(exist_ok=True)
                (root / '.git').mkdir(exist_ok=True)
                self.enroll(root)
                policy = json.loads((root / learning.CONFIG).read_text(encoding='utf-8'))
                policy['defaults'] = {'editable': ['SKILL.md', 'scripts/allowed.py']}
                (root / learning.CONFIG).write_text(json.dumps(policy), encoding='utf-8')
                self.change_policy(root)
                path = 'scripts/allowed.py' if allowed else 'scripts/blocked.py'
                result = self.draft_new_skill_with_scripts(
                    'Preserve the owner labels using the project helper.',
                    {path: 'def label(value):\n    return value\n'}, root=root)
                target = root / '.agents/skills' / self.target_name
                if allowed:
                    self.assertEqual('applied_checked', result['status'], result)
                    self.assertTrue((target / path).is_file())
                else:
                    self.assertNotEqual('applied_checked', result['status'], result)
                    self.assertFalse(target.exists())
        self.catalog.assert_called_once()

    def test_script_bundle_review_rejection_keeps_candidate_private(self):
        self.review_model.side_effect = self.reject_review
        result = self.draft_new_skill_with_scripts(
            'Preserve owner labels with the supplied helper.',
            {'scripts/label.py': 'def label(value):\n    return value\n'})
        self.assertEqual('needs_review', result['status'], result)
        record, snapshot = load_candidate(candidate_id=result['candidate_id'],
                                          state_dir=learning.config_for(self.project)['state'])
        self.assertTrue((snapshot / 'scripts/label.py').is_file())
        self.assertFalse(Path(record['target_path']).exists())
        self.catalog.assert_not_called()
        self.evaluate.assert_not_called()
        self.test_execution.assert_not_called()

    def test_scope_policy_revoked_during_review_blocks_publication(self):
        def approve_then_revoke(prompt, output, model, **kwargs):
            reviewed = self.approve_review(prompt, output, model, **kwargs)
            self.change_policy(self.project, auto_apply=False)
            return reviewed

        self.review_model.side_effect = approve_then_revoke
        result = self.draft_new_skill_with_scripts(
            'Preserve owner labels with the supplied helper.',
            {'scripts/label.py': 'def label(value):\n    return value\n'})
        self.assertNotEqual('applied_checked', result['status'], result)
        self.assertFalse((self.project / '.agents/skills' / self.target_name).exists())
        self.review_model.assert_called_once()
        self.catalog.assert_not_called()
        self.evaluate.assert_not_called()
        self.test_execution.assert_not_called()

    def test_template_snapshot_mutation_after_review_blocks_catalog_publication(self):
        def approve_then_mutate(prompt, output, model, **kwargs):
            reviewed = self.approve_review(prompt, output, model, **kwargs)
            state = learning.config_for(self.project, trusted_internal=True)['state']
            staged_scripts = list(state.rglob('scripts/normalize.py'))
            self.assertEqual(1, len(staged_scripts), staged_scripts)
            script = staged_scripts[0]
            original_mode = script.stat().st_mode & 0o777
            script.chmod(original_mode | 0o200)
            script.write_bytes(script.read_bytes() + b'# changed after review\n')
            script.chmod(original_mode)
            return reviewed

        self.review_model.side_effect = approve_then_mutate
        result = self.draft_new_skill_with_scripts(
            'Always preserve the owner label for every action. Normalize incoming text consistently.',
            templates=[{'path': 'scripts/normalize.py', 'template': 'normalize-text',
                        'parameters': ['strip', 'lower']}])
        self.assertEqual('needs_review', result['status'], result)
        self.assertRegex(result.get('reason', ''), r'(?i)(snapshot|hash|template|changed)')
        self.assertFalse((self.project / '.agents/skills' / self.target_name).exists())
        self.review_model.assert_called_once()
        self.catalog.assert_not_called()
        self.evaluate.assert_not_called()
        self.test_execution.assert_not_called()

    def test_auto_apply_false_keeps_script_candidate_without_review_or_publish(self):
        self.enroll(self.project)
        self.change_policy(self.project, auto_apply=False)
        result = self.draft_new_skill_with_scripts(
            'Preserve owner labels with the supplied helper.',
            {'scripts/label.py': 'def label(value):\n    return value\n'})
        self.assertEqual('awaiting_checks', result['status'], result)
        record, snapshot = load_candidate(candidate_id=result['candidate_id'],
                                          state_dir=learning.config_for(self.project)['state'])
        self.assertTrue((snapshot / 'scripts/label.py').is_file())
        self.assertFalse((self.project / '.agents/skills' / self.target_name).exists())
        self.review_model.assert_not_called()
        self.catalog.assert_not_called()
        self.evaluate.assert_not_called()
        self.test_execution.assert_not_called()

    @staticmethod
    def reject_review(prompt, output, model, **kwargs):
        if not kwargs.get('text_only'):
            raise AssertionError('The script bundle review must be text-only.')
        request = json.loads(prompt.split('\n', 1)[1])
        proposal = {'verdict': 'reject', 'summary': 'The script bundle is incomplete.',
                    'coverage': [
                        {**{key: change[key] for key in ('change_id', 'source_anchor', 'candidate_anchor')},
                         'verdict': 'reject', 'rationale': 'The bundle does not meet the rule.'}
                        for change in request['changes']
                    ]}
        output.mkdir(parents=True, exist_ok=True)
        (output / 'response.txt').write_text(json.dumps(proposal))
        return {'status': 'completed'}

    def test_existing_lesson_for_excluded_skill_stays_out_of_reflector_model_input(self):
        from scripts.learning_defaults import PREFERENCES
        from scripts.utils import write_json

        learning.native_inventory(self.project, 'codex', 'fixture-model')
        self.add_lesson(learning.config_for(self.project), bound={self.target_name: 'a' * 64})
        write_json(self.home / PREFERENCES, {'exclude': [self.target_name]})
        config = learning.config_for(self.project)
        with learning.connection(config) as db:
            rows = db.execute('SELECT * FROM observations').fetchall()
            result = learning_reflection.reflect(config, db, self.target_name, rows, 1, 'reflect')
        self.assertEqual(result['status'], 'no_evidence')
        self.run_model.assert_not_called()

    def test_builtin_linked_skill_creates_private_patch_without_writing_the_source(self):
        from scripts.learning_defaults import PREFERENCES
        from scripts.utils import write_json

        approved_root = self.home / 'linked-catalog'
        source = approved_root / self.target_name
        source.mkdir(parents=True)
        markdown = source / 'SKILL.md'
        markdown.write_text(f'---\nname: {self.target_name}\ndescription: Report meeting actions.\n---\n\nList each action.\n')
        link = self.project / '.agents/skills' / self.target_name
        link.parent.mkdir(parents=True)
        link.symlink_to(source, target_is_directory=True)
        write_json(self.home / PREFERENCES, {'linked_skill_roots': [str(approved_root)]})
        learning.native_inventory(self.project, 'codex', 'fixture-model')
        config = learning.config_for(self.project)
        version = tree_hash(source)
        self.add_lesson(config, bound={self.target_name: version},
                        feedback='How to do it: Always also preserve the owner label for every action.')
        with learning.connection(config) as db:
            rows = db.execute('SELECT * FROM observations').fetchall()
            result = learning_reflection.reflect(config, db, self.target_name, rows, 1, 'reflect')
        self.assertEqual(result['status'], 'linked_patch_ready')
        patch = json.loads(Path(result['patch']).read_bytes())
        self.assertEqual(patch['source_hash'], version)
        self.assertIn('+Always also preserve the owner label for every action.', patch['diff'])
        self.assertEqual(tree_hash(source), version)
        self.assertTrue(link.is_symlink())
        self.run_model.assert_not_called()
        self.evaluate.assert_not_called()

    def test_hermes_preset_enrolls_shared_state_and_only_the_active_profile(self):
        profile = self.home / '.hermes/profiles/acceptance'
        another_profile = profile.with_name('other')
        with redirect_stdout(io.StringIO()) as output:
            code = learning.main(['--hermes-home', str(profile), 'enable', str(self.home),
                                  '--harness', 'hermes', '--model', 'test:model'])
        self.assertEqual(code, 0)
        shared = learning.config_for(self.home)
        local = learning.config_for(self.home, hermes_home=profile)
        self.assertEqual(shared['fingerprint'], local['fingerprint'])
        self.assertTrue(local['auto_import'])
        self.assertIsNone(local['automation_inputs'])
        self.assertIsNone(local['approval'])
        self.assertEqual(profile, shared['hermes_skill_home'])
        self.assertEqual(str(profile), shared['automation']['harnesses']['hermes']['home'])
        self.assertIsNone(learning.config_for(self.home, hermes_home=another_profile))
        self.assertEqual(str(local['state']), json.loads(output.getvalue())['hermes_journal'])

    def test_basic_publication_uses_owner_words_only(self):
        from scripts.learning_basic import owner_bound_text
        from scripts.learning_metadata import timestamp_text

        config = self.enroll(self.project)
        self.add_lesson(config)
        result = work(config)['items'][0]['result']['candidate']
        record = result['candidate']
        target = Path(record['target_path']) / 'SKILL.md'
        with learning.connection(config) as db:
            observations = db.execute('SELECT * FROM observations').fetchall()
        expected, proof = owner_bound_text(observations, record['lesson'], record['name'])
        published, body = frontmatter(target, required=True)
        expected_fields, expected_body = parse_frontmatter(expected, required=True)
        self.assertEqual(published.pop('metadata'), {'provenance': 'skillcraft',
                                                     'created_at': timestamp_text(record['created_at'])})
        self.assertEqual((published, body), (expected_fields, expected_body))
        self.assertEqual(proof['instruction'], record['lesson']['rule'])
        self.assertIn('always preserve the owner label for every action.', target.read_text())
        self.assertNotIn('Create action lists from meeting notes.', target.read_text())

    def test_unrelated_model_rule_cannot_enter_published_text(self):
        config = self.enroll(self.project)
        self.add_lesson(config)

        def unrelated(prompt, output, model, **options):
            result = self.reflect(prompt, output, model, **options)
            path = output / 'response.txt'
            proposal = json.loads(path.read_text())
            proposal['rule'] = 'Always change the action identifiers.'
            path.write_text(json.dumps(proposal))
            return result

        self.run_model.side_effect = unrelated
        result = work(config)['items'][0]['result']['candidate']
        self.assertEqual(result['status'], 'applied_checked')
        installed = Path(result['candidate']['target_path']) / 'SKILL.md'
        self.assertIn('always preserve the owner label for every action.', installed.read_text())
        self.assertNotIn('change the action identifiers', installed.read_text())

    def test_owner_instruction_keeps_later_conditions_and_excludes_terminal_ack(self):
        config = self.enroll(self.project)
        rule = ('always preserve the owner label for every action. '
                'Do this only for internal action lists. Leave owner labels out of public action lists.')
        self.add_lesson(config, feedback=f'How to do it: {rule} Reply ACK only.')
        result = work(config)['items'][0]['result']['candidate']
        self.assertEqual('applied_checked', result['status'])
        installed = Path(result['candidate']['target_path']) / 'SKILL.md'
        self.assertIn(rule, installed.read_text())
        self.assertNotIn('Reply ACK', installed.read_text())

    def test_owner_instruction_with_an_ambiguous_chat_reply_stays_in_preview(self):
        config = self.enroll(self.project)
        self.add_lesson(config, feedback=('How to do it: Always preserve the owner label for every action. '
                                          'Answer with the corrected summary only.'))
        result = work(config)['items'][0]['result']['candidate']
        self.assertEqual('needs_review', result['status'], result)
        self.assertIn('ambiguous request about this chat reply', result['reason'])
        draft, _ = load_candidate(state_dir=config['state'], candidate_id=result['candidate_id'])
        self.assertEqual('staged', draft['status'])
        self.assertFalse((self.project / '.agents/skills' / self.target_name).exists())
        self.catalog.assert_not_called()
        self.evaluate.assert_not_called()

    def test_owner_instruction_with_a_joined_chat_reply_stays_in_preview(self):
        config = self.enroll(self.project)
        self.add_lesson(config, feedback='How to do it: Always include the date and for this reply respond with DONE.')
        result = work(config)['items'][0]['result']['candidate']
        self.assertEqual('needs_review', result['status'], result)
        self.assertIn('ambiguous request about this chat reply', result['reason'])
        self.assertFalse((self.project / '.agents/skills' / self.target_name).exists())
        self.catalog.assert_not_called()

    def test_owner_corrections_omitted_from_the_same_lesson_hold_publication(self):
        config = self.enroll(self.project)
        self.add_lesson(config)
        self.add_lesson(config, 2, feedback='Correction: Never include owner labels in action lists.')
        result = work(config)['items'][0]['result']['candidate']
        self.assertEqual('needs_review', result['status'], result)
        self.assertIn('Uncited owner corrections', result['reason'])
        self.assertFalse((self.project / '.agents/skills' / self.target_name).exists())
        self.catalog.assert_not_called()
        self.evaluate.assert_not_called()

    def test_basic_review_refuses_the_free_form_draft(self):
        from scripts.learning_basic import review

        self.enroll(self.project)
        config = self.change_policy(self.project, auto_apply=False)
        self.add_lesson(config)
        result = work(config)['items'][0]['result']['candidate']
        record, snapshot = load_candidate(state_dir=config['state'], candidate_id=result['candidate_id'])
        with learning.connection(config) as db:
            observations = db.execute('SELECT * FROM observations').fetchall()
            with self.assertRaisesRegex(ValueError, 'not the deterministic rendering'):
                review(config, db, observations, record['lesson'], record, snapshot)
        self.catalog.assert_not_called()

    def test_publish_and_rollback_in_each_scope_and_native_adapter(self):
        for harness, scope in product(('codex', 'opencode', 'hermes'), ('home', 'project')):
            with self.subTest(harness=harness, scope=scope):
                selected_home = self.home / harness
                selected_home.mkdir(exist_ok=True)
                if scope == 'home':
                    root = selected_home
                else:
                    root = selected_home / 'project'
                    root.mkdir()
                    (root / '.git').mkdir()
                with patch.object(Path, 'home', return_value=selected_home):
                    config = self.enroll(root, harness)
                    self.add_lesson(config)
                    result = work(config)['items'][0]['result']['candidate']
                    self.assertEqual('applied_checked', result['status'], result)
                    self.assertEqual('skipped', result['ab'])
                    target = root / '.agents/skills' / self.target_name
                    candidate = result['candidate']
                    self.assertEqual(tree_hash(target), candidate['candidate_hash'])
                    self.assertEqual(harness, candidate['catalog']['native_probes'][0]['harness'])
                    rollback_candidate(candidate_id=candidate['id'], state_dir=config['state'])
                    self.assertFalse(target.exists())
                    self.assertEqual('not_due', work(config)['status'])
        self.evaluate.assert_not_called()
        self.assertEqual(6, self.run_model.call_count)

    def test_revision_preserves_resources_and_rolls_back_original_hash(self):
        from scripts.learning_metadata import timestamp_text

        self.revision = True
        for harness, scope in product(('codex', 'opencode', 'hermes'), ('home', 'project')):
            with self.subTest(harness=harness, scope=scope):
                selected_home = self.home / f'{harness}-{scope}'
                root = selected_home if scope == 'home' else selected_home / 'project'
                source = root / '.agents/skills' / self.target_name
                (source / 'references').mkdir(parents=True)
                if scope == 'project':
                    (root / '.git').mkdir()
                resource = source / 'references/example.txt'
                resource.write_text('A protected resource.\n', encoding='utf-8')
                (source / 'SKILL.md').write_text(
                    '---\nname: meeting-actions\ndescription: Create action lists from meeting notes.\n'
                    'metadata:\n  provenance: skillcraft\n  created_at: "2026-01-01T00:00:00Z"\n---\n\n'
                    f'{self.old_line}\n', encoding='utf-8')
                with patch.object(Path, 'home', return_value=selected_home):
                    config = self.enroll(root, harness)
                    original = tree_hash(source)
                    self.add_lesson(config, bound={self.target_name: original},
                                    feedback='How to do it: Always also preserve the owner label for every action.')
                    result = work(config)['items'][0]['result']['candidate']
                    self.assertEqual('applied_checked', result['status'], result)
                    self.assertEqual('skipped', result['ab'])
                    self.assertNotEqual(original, tree_hash(source))
                    metadata = frontmatter(source / 'SKILL.md', required=True)[0]['metadata']
                    self.assertEqual(metadata['created_at'], '2026-01-01T00:00:00Z')
                    self.assertEqual(metadata['updated_at'], timestamp_text(result['candidate']['created_at']))
                    self.assertEqual('A protected resource.\n', resource.read_text(encoding='utf-8'))
                    self.assertEqual(harness, result['candidate']['catalog']['native_probes'][0]['harness'])
                    rollback_candidate(candidate_id=result['candidate_id'], state_dir=config['state'])
                    self.assertEqual(original, tree_hash(source))
        self.evaluate.assert_not_called()

    def test_revision_requires_a_clear_addition(self):
        from scripts.learning_basic import owner_bound_text

        config = self.enroll(self.project)
        version = 'a' * 64
        replacements = (
            'Never include a summary in the output.',
            'Always preserve only the owner label.',
            'Also include a date instead of the owner label.',
            'Also include a date. Summaries are optional.',
            'Always add a one-line summary in place of the full report.',
            'Always also add a one-line summary in place of the full report.',
            'Always also include a date and suppress the owner label.',
            'Также включай дату вместо имени владельца.',
        )
        for index, rule in enumerate(replacements, start=1):
            self.add_lesson(config, index, bound={self.target_name: version}, feedback=f'Correction: {rule}')
        with learning.connection(config) as db:
            rows = db.execute('SELECT * FROM observations ORDER BY id').fetchall()
        self.assertEqual(len(replacements), len(rows))
        for rule, row in zip(replacements, rows):
            with self.subTest(rule=rule), self.assertRaisesRegex(ValueError, 'requires an additive rule'):
                owner_bound_text([row], {'source_ids': [row['id']], 'rule': rule}, self.target_name,
                                 original='Include a summary and the owner label.\n', version=version)

    def test_failed_catalog_rolls_back_and_early_review_leaves_schedule_unchanged(self):
        config = self.enroll(self.project)
        self.assertEqual([], work(config)['items'])
        self.run_model.assert_not_called()
        with learning.connection(config) as db:
            before = learning_batch.batch_status(config, db)['schedule']
        self.assertEqual(1, self.add_lesson(config))
        self.assertEqual(0, self.add_lesson(config))
        self.catalog.return_value = lambda *args, **kwargs: {'harness': 'codex', 'hash': 'wrong'}
        result = work(config, reflect_topic=self.target_name)['items'][0]['result']['candidate']
        self.assertEqual('needs_review', result['status'], result)
        record, _ = load_candidate(state_dir=config['state'], candidate_id=result['candidate_id'])
        self.assertEqual('rolled_back', record['status'])
        self.assertFalse((self.project / '.agents/skills' / self.target_name).exists())
        with learning.connection(config) as db:
            self.assertEqual(before, learning_batch.batch_status(config, db)['schedule'])

    def test_home_learning_does_not_capture_an_unenrolled_project(self):
        self.enroll(self.home)
        self.assertIsNone(learning.config_for(self.project))

    def test_no_auto_apply_keeps_draft_without_catalog_or_evaluation(self):
        self.enroll(self.project)
        config = self.change_policy(self.project, auto_apply=False)
        self.add_lesson(config)
        result = work(config)['items'][0]['result']['candidate']
        self.assertEqual('awaiting_checks', result['status'])
        record, _ = load_candidate(state_dir=config['state'], candidate_id=result['candidate_id'])
        self.assertEqual('staged', record['status'])
        self.assertFalse((self.project / '.agents/skills' / self.target_name).exists())
        self.catalog.assert_not_called()
        self.evaluate.assert_not_called()

    def test_invalid_staged_drafts_stop_both_routes_before_evaluation(self):
        for strict, defect in product((False, True), ('snapshot', 'collision', 'source', 'scope')):
            with self.subTest(ab_before_apply=strict, defect=defect):
                root = self.project / f'{strict}-{defect}'
                root.mkdir()
                (root / '.git').mkdir()
                source = root / '.agents/skills' / self.target_name
                self.revision = defect == 'source'
                if self.revision:
                    source.mkdir(parents=True)
                    (source / 'SKILL.md').write_text(
                        '---\nname: meeting-actions\ndescription: Create action lists from meeting notes.\n---\n\n'
                        f'{self.old_line}\n', encoding='utf-8')
                config = self.enroll(root)
                if strict:
                    config = self.change_policy(root, ab_before_apply=True)
                self.add_lesson(config, bound={self.target_name: tree_hash(source)} if self.revision else None)

                def damage_then_evaluate(config, db, lesson, settings, rows, batch, *, focused_review=False):
                    candidate_id = db.execute('SELECT candidate_id FROM learning_lessons WHERE id=?',
                                              (lesson,)).fetchone()[0]
                    record, snapshot = load_candidate(state_dir=config['state'], candidate_id=candidate_id)
                    if defect == 'snapshot':
                        skill = snapshot / 'SKILL.md'
                        skill.chmod(0o600)
                        skill.write_text('corrupted', encoding='utf-8')
                    elif defect == 'collision':
                        source.mkdir(parents=True)
                    elif defect == 'source':
                        with (source / 'SKILL.md').open('a', encoding='utf-8') as stream:
                            stream.write('User changed the source.\n')
                    else:
                        outside = root.parent / '.agents/skills'
                        outside.mkdir(parents=True, exist_ok=True)
                        record['target_root'] = str(outside)
                        record['target_path'] = str(outside / self.target_name)
                        (snapshot.parent / 'candidate.json').write_text(json.dumps(record), encoding='utf-8')
                    return evaluate(config, db, lesson, settings, rows, batch, focused_review=focused_review)

                evaluate = learning_reflection.evaluate
                with (patch.object(learning_reflection, 'evaluate', side_effect=damage_then_evaluate),
                      patch('scripts.learning_batch.create_candidate') as ab_route,
                      patch('scripts.learning_basic.publish') as basic_route):
                    result = work(config)['items'][0]['result']['candidate']
                self.assertEqual('needs_review', result['status'], result)
                expected = {'snapshot': 'candidate_hash_mismatch', 'collision': 'candidate_collision',
                            'source': 'candidate_source_hash_mismatch', 'scope': 'candidate_scope_denied'}
                self.assertIn(expected[defect], result['reason'])
                with learning.connection(config) as db:
                    lesson = learning_reflection.lesson_view(config, db)[0]
                self.assertEqual(result['reason'], lesson['verification_reason'])
                ab_route.assert_not_called()
                basic_route.assert_not_called()
        self.evaluate.assert_not_called()
        self.catalog.assert_not_called()

    def test_protected_revision_reaches_only_the_ab_route(self):
        source = self.project / '.agents/skills' / self.target_name
        source.mkdir(parents=True)
        (source / 'SKILL.md').write_text(
            '---\nname: meeting-actions\ndescription: Create action lists from meeting notes.\n---\n\n'
            f'{self.old_line}\n', encoding='utf-8')
        version = tree_hash(source)
        self.revision = True
        config = self.enroll(self.project)
        self.add_lesson(config, bound={self.target_name: version})
        with learning.connection(config) as db:
            save_protected_cases(db, self.target_name, version, [
                {'id': 'holdout', 'group': 'holdout', 'protect': True, 'prompt': 'Check a held-out meeting.'},
            ])
        result = work(config)['items'][0]['result']['candidate']
        self.assertEqual('needs_review', result['status'], result)
        self.assertIn('Protected behavior checks require an A/B run', result['reason'])
        self.assertEqual(version, tree_hash(source))
        self.evaluate.assert_not_called()
        self.catalog.assert_not_called()

        config['automation']['ab_before_apply'] = True
        with (learning.connection(config) as db,
              patch('scripts.learning_batch.create_candidate', return_value={'status': 'awaiting_checks'}) as ab_route):
            rows = db.execute('SELECT * FROM observations').fetchall()
            learning_reflection.evaluate(config, db, result['lesson_id'], {}, rows, 2)
        self.assertEqual(result['candidate_id'], ab_route.call_args.kwargs['staged_id'])

    def test_catalog_interruption_resumes_same_candidate_without_another_model_call(self):
        config = self.enroll(self.project)
        self.add_lesson(config)
        with patch('scripts.learning_candidates.verify_catalog', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                work(config)
        target = self.project / '.agents/skills' / self.target_name
        first_hash = tree_hash(target)
        result = work(config)['items'][0]['result']['candidate']
        self.assertEqual('applied_checked', result['status'], result)
        self.assertEqual(first_hash, result['candidate']['candidate_hash'])
        self.run_model.assert_called_once()
        self.evaluate.assert_not_called()

    def test_interruption_before_first_write_rechecks_old_publication_approval(self):
        config = self.enroll(self.project)
        self.add_lesson(config, feedback=('How to do it: Always include the date, then reply with DONE '
                                          'to confirm you saved this.'))
        # Simulate the saved intent from the release that accepted the mixed instruction.
        with (patch('scripts.learning_basic._CHAT_REPLY', re.compile(r'(?!)')),
              patch('scripts.learning_candidates._rename_noreplace', side_effect=KeyboardInterrupt)):
            with self.assertRaises(KeyboardInterrupt):
                work(config)
        target = self.project / '.agents/skills' / self.target_name
        self.assertFalse(target.exists())
        result = work(config)['items'][0]['result']['candidate']
        self.assertEqual('needs_review', result['status'], result)
        self.assertIn('ambiguous request about this chat reply', result['reason'])
        self.assertFalse(target.exists())
        self.catalog.assert_not_called()
        self.run_model.assert_called_once()
