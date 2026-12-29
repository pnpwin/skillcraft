"""Shared static publication tests with real staging, promotion, and rollback."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import learning, learning_candidates, learning_promotion, learning_worker
from scripts.learning_script_apply import publish_script_draft
from scripts.utils import digest, read_json, tree_hash, write_json
from tests.revision_review_fixtures import approved_review_response


class ScriptApplyTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        home = Path(directory).resolve()
        self.enterContext(patch.dict(os.environ, {'HOME': str(home), learning.INTERNAL: '0'}))
        self.project = home / 'project'
        self.name = 'script-fixture'
        relative = f'.agents/skills/{self.name}'
        self.source = self.project / relative
        (self.source / 'scripts').mkdir(parents=True)
        self.skill = f'---\nname: {self.name}\ndescription: Report a synthetic fixture.\n---\nReport the fixture marker.\n'
        (self.source / 'SKILL.md').write_text(self.skill)
        self.original = '# Preserve this comment.\nVALUE = "old"\n'
        (self.source / 'scripts/fixture.py').write_text(self.original)
        self.definition = {
            'schema_version': 1, 'enabled': True,
            'skills': {self.name: {'source': relative, 'editable': ['scripts/*.py'],
                                   'harnesses': {'codex': {'model': 'test-model'}}}},
            'automation': {'improve': True, 'reflect': True, 'auto_apply': True, 'ab_before_apply': False},
        }
        self.enable_policy()
        self.draft = home / 'draft'
        (self.draft / 'scripts').mkdir(parents=True)
        (self.draft / 'SKILL.md').write_text(self.skill)
        self.enterContext(patch.object(learning_promotion, 'verify_code', side_effect=AssertionError('candidate execution')))

    def enable_policy(self, *, requires_ab=False):
        self.definition['automation']['ab_before_apply'] = requires_ab
        write_json(self.project / learning.CONFIG, self.definition)
        self.assertEqual(learning.main(['enable', str(self.project)]), 0)
        self.config = learning.config_for(self.project)
        self.settings = self.config['skills'][self.name]
        self.marker = self.config['state'] / 'enabled'
        self.approval = digest(self.marker), self.marker.stat().st_mtime_ns

    def stage(self, **scripts):
        for name, body in scripts.items():
            (self.draft / 'scripts' / name).write_text(body)
        return learning_candidates.stage_candidate(
            content_path=self.draft, state_dir=self.config['state'], project_root=self.project, name=self.name,
            kind='revision', source_path=self.source, enrolled_source=self.source, requires_manual_apply=True,
        )

    def stage_reference(self, *, skill=None, editable=None, **references):
        (self.draft / 'references').mkdir(exist_ok=True)
        for name, body in references.items():
            path = self.draft / 'references' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        if skill is not None:
            (self.draft / 'SKILL.md').write_text(skill)
        self.definition['skills'][self.name]['editable'] = editable or ['SKILL.md', 'references/*.md']
        self.enable_policy()
        return learning_candidates.stage_candidate(
            content_path=self.draft, state_dir=self.config['state'], project_root=self.project, name=self.name,
            kind='revision', source_path=self.source, enrolled_source=self.source, requires_manual_apply=True,
        )

    def apply(self, candidate, catalog=None, *, expect_review=True, origin='reflect', ab_inputs=None,
              review_files=None):
        def probe(*_args):
            return catalog or (lambda path, **_: {'path': str(path), 'hash': tree_hash(path), 'enabled': True})

        def review(prompt, output, *_args, **_kwargs):
            if review_files is not None:
                payload = json.loads(prompt.split('\n', 1)[1])
                self.assertEqual(set(payload['files']), set(review_files))
            return approved_review_response(prompt, output)

        with (patch.object(learning_worker, 'run_model', side_effect=review) as judge,
              patch.object(learning_candidates, 'native_catalog_probe', side_effect=probe)):
            record = publish_script_draft(self.config, candidate, self.settings, origin=origin, ab_inputs=ab_inputs)
        if expect_review:
            self.assertTrue(judge.call_args.kwargs['text_only'])
        else:
            judge.assert_not_called()
        return record

    def test_static_publisher_checks_task_origin_against_actual_script_diff(self):
        (self.draft / 'scripts/fixture.py').write_text(self.original.replace('old', 'new'))
        candidate = learning_candidates.stage_candidate(
            content_path=self.draft, state_dir=self.config['state'], project_root=self.project, name=self.name,
            kind='revision', source_path=self.source, enrolled_source=self.source, requires_manual_apply=True,
            lesson={'task_evidence': [{'id': 42}], 'script_changes': []})
        with self.assertRaisesRegex(ValueError, 'verified native results'):
            self.apply(candidate, origin='scheduled', expect_review=False)
        self.assertEqual(tree_hash(self.source), candidate['source_hash'])

    def test_static_publisher_checks_task_origin_against_actual_reference_diff(self):
        self.definition['skills'][self.name]['editable'].append('references/*.md')
        self.enable_policy()
        for root in (self.source, self.draft):
            (root / 'SKILL.md').write_text(self.skill + 'Read [rules](references/rules.md) first.\n')
            (root / 'references').mkdir()
        (self.draft / 'scripts/fixture.py').write_text(self.original)
        (self.source / 'references/rules.md').write_text('Read the ledger.\n')
        (self.draft / 'references/rules.md').write_text('Read the latest ledger.\n')
        candidate = learning_candidates.stage_candidate(
            content_path=self.draft, state_dir=self.config['state'], project_root=self.project, name=self.name,
            kind='revision', source_path=self.source, enrolled_source=self.source, requires_manual_apply=True,
            lesson={'task_evidence': [{'id': 42}], 'reference_changes': []})
        with self.assertRaisesRegex(ValueError, 'verified native results'):
            self.apply(candidate, origin='scheduled', expect_review=False)
        self.assertEqual(tree_hash(self.source), candidate['source_hash'])

    def test_curator_pin_protects_script_revision_even_without_ab(self):
        from scripts.learning_curator import dispatch

        before = tree_hash(self.source)
        candidate = self.stage(**{'fixture.py': self.original.replace('old', 'new')})
        dispatch('pin', root=self.project, skill=self.name, source=self.settings['source'])
        with self.assertRaisesRegex(ValueError, 'pinned'):
            self.apply(candidate)
        self.assertEqual(tree_hash(self.source), before)
        dispatch('unpin', root=self.project, skill=self.name)
        self.assertEqual(self.apply(candidate)['status'], 'applied_checked')
        self.assertEqual(tree_hash(self.source), candidate['candidate_hash'])

    def test_publishes_new_and_changed_scripts_without_running_either(self):
        candidate = self.stage(**{'fixture.py': self.original.replace('old', 'new'),
                                  'extra.py': 'VALUE = "extra"\n'})
        record = self.apply(candidate)
        self.assertEqual('applied_checked', record['status'])
        self.assertEqual('static_review', record['code_verification'])
        self.assertEqual(candidate['candidate_hash'], tree_hash(self.source))
        self.assertEqual(self.approval, (digest(self.marker), self.marker.stat().st_mtime_ns))
        self.assertIn('# Preserve this comment.', (self.source / 'scripts/fixture.py').read_text())
        self.assertTrue((self.source / 'scripts/extra.py').is_file())

    def test_scoped_script_publication_allows_only_the_generated_skill_stamp(self):
        skill = self.skill.replace('\n---\n', '\nmetadata:\n  provenance: skillcraft\n---\n')
        body = skill.replace('\n', '\r\n').encode()
        for root in (self.source, self.draft):
            (root / 'SKILL.md').write_bytes(body)
        draft_skill = self.draft / 'SKILL.md'
        original_mode = draft_skill.stat().st_mode & 0o777
        draft_skill.chmod(original_mode | 0o100)
        candidate = self.stage(**{'fixture.py': self.original.replace('old', 'new')})
        with self.assertRaisesRegex(ValueError, 'cannot remove files or change existing permissions'):
            self.apply(candidate)
        self.assertEqual(tree_hash(self.source), candidate['source_hash'])
        draft_skill.chmod(original_mode)
        candidate = self.stage(**{'fixture.py': self.original.replace('old', 'new')})

        record = self.apply(candidate, review_files={'scripts/fixture.py'})

        self.assertEqual(record['status'], 'applied_checked')
        self.assertEqual(tree_hash(self.source), candidate['candidate_hash'])
        applied = (self.source / 'SKILL.md').read_bytes()
        stamp = [line for line in applied.splitlines(keepends=True) if b'updated_at:' in line]
        self.assertEqual(len(stamp), 1)
        self.assertTrue(stamp[0].endswith(b'\r\n'))
        self.assertEqual(applied.replace(stamp[0], b''), body)

    def test_scoped_reference_publication_allows_a_stamp_but_requires_editable_for_a_new_link(self):
        skill = self.skill.replace('\n---\n', '\nmetadata:\n  provenance: skillcraft\n---\n')
        linked_skill = skill + '\n- [owner rules](references/owner-rules.md)\n'
        (self.source / 'SKILL.md').write_text(skill, encoding='utf-8')
        candidate = self.stage_reference(skill=linked_skill, editable=['references/*.md'],
                                         **{'owner-rules.md': 'Follow the owner rules.\n'})
        with self.assertRaisesRegex(ValueError, 'SKILL.md'):
            self.apply(candidate)
        self.assertEqual(tree_hash(self.source), candidate['source_hash'])

        linked_bytes = linked_skill.replace('\n', '\r\n').encode()
        for root in (self.source, self.draft):
            (root / 'SKILL.md').write_bytes(linked_bytes)
        (self.source / 'references').mkdir()
        (self.source / 'references/owner-rules.md').write_text('Read the owner rules.\n', encoding='utf-8')
        candidate = self.stage_reference(editable=['references/*.md'],
                                         **{'owner-rules.md': 'Follow the owner rules.\n'})

        record = self.apply(candidate, review_files={'references/owner-rules.md'})

        self.assertEqual(record['status'], 'applied_checked')
        self.assertEqual(tree_hash(self.source), candidate['candidate_hash'])
        self.assertIn(b'updated_at:', (self.source / 'SKILL.md').read_bytes())

    def test_publishes_reachable_reference_and_safe_skill_link_without_execution(self):
        reference = 'references/owner-rules.md'
        skill = self.skill.replace('\n---\n', '\nmetadata:\n  provenance: skillcraft\n---\n')
        (self.source / 'SKILL.md').write_bytes(skill.replace('\n', '\r\n').encode())
        linked_skill = skill + f'\n- [owner rules]({reference})\n'
        candidate = self.stage_reference(skill=linked_skill, **{'owner-rules.md': '# Owner rules\nPreserve the exact label.\n'})
        record = self.apply(candidate, review_files={'SKILL.md', reference})
        self.assertEqual('applied_checked', record['status'])
        self.assertEqual('static_review', record['code_verification'])
        self.assertEqual(candidate['candidate_hash'], tree_hash(self.source))
        self.assertIn(f']({reference})', (self.source / 'SKILL.md').read_text())
        self.assertTrue((self.source / reference).is_file())

    def test_reference_publication_rejects_broken_or_unreachable_links_before_write(self):
        cases = [
            (self.skill + '\n- [owner rules](references/owner-rules.md)\n',
             {'owner-rules.md': '[Missing](missing.md)\n'}, 'Broken or unsafe local reference link'),
            (self.skill, {'owner-rules.md': '# Owner rules\n'}, 'not reachable from SKILL.md'),
        ]
        for skill, refs, reason in cases:
            with self.subTest(reason=reason):
                candidate = self.stage_reference(skill=skill, **refs)
                with self.assertRaisesRegex(ValueError, reason):
                    self.apply(candidate)
                self.assertEqual(candidate['source_hash'], tree_hash(self.source))
                for name in refs:
                    (self.source / 'references' / name).unlink(missing_ok=True)

    def test_script_ab_preserves_issued_request_when_opencode_disappears(self):
        from scripts import learning_dispatch as dispatch

        self.enable_policy(requires_ab=True)
        candidate = self.stage(**{'extra.py': 'VALUE = "new"\n'})
        requests = []

        def interrupted(_config, _name, _source, _snapshot, _record, attempt, *_args, **_kwargs):
            folder = attempt / 'opencode/runs/case/active'
            dispatch.start_preparation(folder, 'c' * 32)
            requests.append((folder / 'request.pending.json').replace(folder / 'request.json'))
            raise dispatch.Deferred('opencode_unavailable')

        with (patch('scripts.learning_script_apply._qualify_ab', side_effect=interrupted),
              self.assertRaises(dispatch.PartialValidation)):
            self.apply(candidate, ab_inputs={'train': [], 'holdout': []})
        self.assertTrue(requests[0].is_file())
        self.assertEqual(candidate['source_hash'], tree_hash(self.source))

    def test_strict_policy_publishes_after_independent_gain_and_reuses_bound_ab(self):
        self.enable_policy(requires_ab=True)
        candidate = self.stage(**{'extra.py': 'VALUE = "new"\n'})
        inputs = {
            'train': [{'id': 'train-script', 'prompt': 'Predict the existing fixture output.'}],
            'holdout': [{'id': 'new-script', 'prompt': 'Predict the new helper output.'}],
            'fixture_base': self.project,
        }
        with self.assertRaisesRegex(ValueError, 'approved training and independent holdout'):
            self.apply(candidate)

        def compared(_config, _name, snapshots, cases, _output, _harness, _models, *, repeats, **kwargs):
            kwargs['before_model']()
            return {
                'complete': True,
                'snapshot_hashes': {label: tree_hash(path) for label, path in snapshots.items()},
                'comparisons': {'previous_skill': {'paired': len(cases) * repeats, 'checks': [
                    {'case_id': row['id'], 'baseline_passes': repeats if row['id'] == 'train-script' else 0,
                     'active_passes': repeats, 'deterministic': True, 'protected': row['id'] == 'train-script'}
                    for row in cases
                ]}},
            }

        def interrupt(_path, **_kwargs):
            raise KeyboardInterrupt

        with patch('scripts.learning_script_ab.evaluate_static_pair', side_effect=compared) as evaluate:
            with self.assertRaises(KeyboardInterrupt):
                self.apply(candidate, ab_inputs=inputs, catalog=interrupt)
            record = self.apply(candidate, expect_review=False)
            evaluate.assert_called_once()
        self.assertEqual('applied_checked', record['status'])
        self.assertEqual('passed', record['script_ab']['status'])
        self.assertEqual('static_review', record['code_verification'])
        self.assertEqual(candidate['candidate_hash'], tree_hash(self.source))
        self.assertEqual(self.approval, (digest(self.marker), self.marker.stat().st_mtime_ns))

    def test_strict_policy_holds_drafts_without_holdout_gain_or_with_a_regression(self):
        self.enable_policy(requires_ab=True)
        candidate = self.stage(**{'extra.py': 'VALUE = "new"\n'})
        inputs = {
            'train': [{'id': 'train-script', 'prompt': 'Predict the existing fixture output.'}],
            'holdout': [{'id': 'new-script', 'prompt': 'Predict the new helper output.'}],
            'fixture_base': self.project,
        }
        for regression, reason in [(False, 'improvement on an independent holdout'),
                                   (True, 'regression or failed a protected check')]:
            with self.subTest(regression=regression):
                result = {
                    'complete': True,
                    'snapshot_hashes': {'with_skill': candidate['candidate_hash'], 'previous_skill': candidate['source_hash']},
                    'comparisons': {'previous_skill': {'paired': 6, 'checks': [
                        {'case_id': 'train-script', 'baseline_passes': 3, 'active_passes': 0 if regression else 3,
                         'deterministic': True, 'protected': True},
                        {'case_id': 'new-script', 'baseline_passes': 0, 'active_passes': 3 if regression else 0,
                         'deterministic': True, 'protected': False},
                    ]}},
                }
                with (patch('scripts.learning_script_ab.evaluate_static_pair', return_value=result),
                      self.assertRaisesRegex(ValueError, reason)):
                    self.apply(candidate, ab_inputs=inputs)
                self.assertEqual(candidate['source_hash'], tree_hash(self.source))

    def test_rejects_invalid_syntax_and_removed_comments_before_writing(self):
        for name, contents, reason in [
            ('extra.py', 'return 1\n', 'Invalid Python syntax'),
            ('fixture.py', 'VALUE = "new"\n', 'comment'),
        ]:
            with self.subTest(name=name):
                candidate = self.stage(**{name: contents})
                with self.assertRaisesRegex(ValueError, reason):
                    self.apply(candidate)
                self.assertEqual(candidate['source_hash'], tree_hash(self.source))
                (self.draft / 'scripts' / name).unlink()

    def test_rejects_paths_outside_editable_and_changed_source(self):
        candidate = self.stage(**{'extra.sh': 'printf "old"\n'})
        with self.assertRaisesRegex(ValueError, 'unapproved path'):
            self.apply(candidate)
        (self.draft / 'scripts/extra.sh').unlink()
        candidate = self.stage(**{'extra.py': 'VALUE = "new"\n'})
        (self.source / 'SKILL.md').write_text(self.skill + 'Keep this owner change.\n')
        with self.assertRaisesRegex(ValueError, 'source changed'):
            self.apply(candidate)
        self.assertFalse((self.source / 'scripts/extra.py').exists())

    def test_failed_catalog_probe_restores_the_original(self):
        candidate = self.stage(**{'extra.py': 'VALUE = "new"\n'})
        with self.assertRaisesRegex(ValueError, 'promotion rolled back'):
            self.apply(candidate, catalog=lambda path, **_: {'path': str(path), 'hash': 'wrong', 'enabled': True})
        self.assertEqual(candidate['source_hash'], tree_hash(self.source))

    def test_interrupted_catalog_probe_reuses_exact_static_receipt(self):
        candidate = self.stage(**{'extra.py': 'VALUE = "new"\n'})

        def interrupt(_path, **_kwargs):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.apply(candidate, catalog=interrupt)
        pending, _ = learning_candidates.load_candidate(candidate_id=candidate['id'], state_dir=self.config['state'])
        self.assertEqual('applying', pending['status'])
        self.assertEqual(candidate['candidate_hash'], tree_hash(self.source))

        record = self.apply(candidate, expect_review=False)
        self.assertEqual('applied_checked', record['status'])
        self.assertEqual(pending['revision_review'], record['revision_review'])

    def test_rollback_recovers_exchange_before_catalog_state_is_saved(self):
        candidate = self.stage(**{'extra.py': 'VALUE = "new"\n'})
        state = self.config['state']
        save = learning_candidates._save_candidate_unlocked

        def stop_after_exchange(state_dir, candidate_id, record, revision):
            promotion = record.get('promotion')
            if record['status'] == 'applying' and promotion and not promotion['pending']:
                raise KeyboardInterrupt
            return save(state_dir, candidate_id, record, revision)

        with (patch.object(learning_candidates, '_save_candidate_unlocked', side_effect=stop_after_exchange),
              self.assertRaises(KeyboardInterrupt)):
            self.apply(candidate, origin='scheduled')

        pending, _ = learning_candidates.load_candidate(candidate_id=candidate['id'], state_dir=state)
        self.assertTrue(pending['promotion']['pending'])
        self.assertEqual(candidate['candidate_hash'], tree_hash(self.source))
        record = learning_candidates.rollback_candidate(
            candidate_id=candidate['id'], state_dir=state, enrolled_source=self.source,
        )
        self.assertEqual('rolled_back', record['status'])
        self.assertEqual(candidate['source_hash'], tree_hash(self.source))

    def test_scheduled_worker_recovers_an_interrupted_static_publication(self):
        self.enable_policy(requires_ab=True)
        state = self.config['state']
        for batch, catalog_ok in enumerate((True, False), start=1):
            with self.subTest(catalog_ok=catalog_ok), learning.connection(self.config) as db:
                candidate = self.stage(**{'extra.py': f'VALUE = {batch}\n'})
                checkpoint = db.execute(
                    "INSERT INTO checkpoints(witness,status) VALUES (?,'done')",
                    (f'automation:{batch}:{self.name}',),
                ).lastrowid
                attempt = state / 'revisions' / str(checkpoint) / self.name
                attempt.mkdir(parents=True)
                report_path = attempt / 'report.json'
                write_json(report_path, {'scheduled': True, 'status': 'publishing_script',
                                         'source_canonical': str(self.source), 'skill': self.name,
                                         'candidate_id': candidate['id'], 'candidate_hash': candidate['candidate_hash'],
                                         'before': candidate['source_hash'], 'policy_hash': self.config['fingerprint']})
                protected_case = {'id': 'session-success', 'group': 'session-family',
                                  'prompt': 'Keep the successful session behavior.', 'protect': True,
                                  'checks': [{'type': 'exists', 'file': 'result.txt'}],
                                  'files': [{'path': 'notes.md'}], 'session_fixture_hashes': {'notes.md': 'fixture-hash'}}
                write_json(attempt / 'activation-intent.json', {
                    'schema_version': 1, 'source': str(self.source), 'name': self.name,
                    'before_hash': candidate['source_hash'], 'after_hash': candidate['candidate_hash'],
                    'passed_ab': False, 'protected_cases': [protected_case],
                })
                revision = db.execute(
                    "INSERT INTO revisions(checkpoint,skill,version,status,path) VALUES (?,?,?,'running',?)",
                    (checkpoint, self.name, candidate['source_hash'], str(attempt)),
                ).lastrowid
                db.commit()

                def interrupted(_path, **_kwargs):
                    raise KeyboardInterrupt

                holdout_case = {'id': 'independent-holdout', 'group': 'independent-family',
                                'prompt': 'Improve the independent behavior.', 'checks': []}
                ab_inputs = {'train': [protected_case], 'holdout': [holdout_case],
                             'fixture_base': self.project, 'protected': {'session-success'}}

                def compared(_config, _name, snapshots, cases, _output, _harness, _models, *, repeats, **_kwargs):
                    return {
                        'complete': True,
                        'snapshot_hashes': {label: tree_hash(path) for label, path in snapshots.items()},
                        'comparisons': {'previous_skill': {
                            'paired': len(cases) * repeats,
                            'checks': [{'case_id': row['id'], 'baseline_passes': 0 if row['id'] == 'independent-holdout' else repeats,
                                        'active_passes': repeats, 'deterministic': True,
                                        'protected': row.get('protect', False)} for row in cases],
                        }},
                    }

                with patch('scripts.learning_script_ab.evaluate_static_pair', side_effect=compared):
                    with self.assertRaises(KeyboardInterrupt):
                        self.apply(candidate, catalog=interrupted, origin='scheduled', ab_inputs=ab_inputs)
                self.assertEqual(candidate['candidate_hash'], tree_hash(self.source))

                def probe(path, **_kwargs):
                    return {'path': str(path), 'hash': tree_hash(path) if catalog_ok else 'wrong', 'enabled': True}

                with (patch.object(learning_candidates, 'native_catalog_probe', return_value=probe),
                      patch.object(learning_worker, 'run_model', side_effect=AssertionError('second model call'))):
                    outcome = learning_worker.scheduled_revision(self.config, db, self.name, self.settings, [], batch)
                expected = 'applied' if catalog_ok else 'awaiting_checks'
                self.assertEqual(expected, outcome['status'])
                self.assertEqual(expected, db.execute('SELECT status FROM revisions WHERE id=?', (revision,)).fetchone()[0])
                self.assertEqual(expected, read_json(report_path)['status'])
                self.assertEqual(candidate['candidate_hash' if catalog_ok else 'source_hash'], tree_hash(self.source))
                self.assertEqual(catalog_ok, read_json(attempt / 'activation-intent.json')['passed_ab'])
                saved = db.execute('SELECT payload FROM protected_session_cases WHERE skill=? AND version=?',
                                   (self.name, candidate['candidate_hash'])).fetchall()
                self.assertEqual(1 if catalog_ok else 0, len(saved))
                if saved:
                    self.assertEqual('session-success', json.loads(saved[0]['payload'])['id'])
