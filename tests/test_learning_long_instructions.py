import json
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import learning, learning_reflection, learning_worker
from scripts.learning_instruction_context import TASK_CATALOG_BODY_BYTES, TASK_SKILL_BYTES
from scripts.utils import parse_frontmatter, tree_hash, write_json


class LongInstructionsTests(unittest.TestCase):
    anchor = 'After delivery, check the last report for duplicate rows.'
    size = 115_057

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.config = {'root': self.home, 'scope': 'home', 'state': self.home / 'learning-test',
                       'skills': {}, 'fingerprint': 'test', 'automation': {'ab_before_apply': True}}
        self.config['state'].mkdir()

    def make_skill(self, name, size=None, *, eol='\n', config=None):
        config = config or self.config
        relative = f'.agents/skills/{name}'
        source = config['root'] / relative
        source.mkdir(parents=True)
        header = eol.join(('---', f'name: {name}', 'description: Process account ledgers from supplied data.', '---', ''))
        tail = self.anchor + eol
        remaining = (size or self.size) - len(header) - len(tail)
        body = []
        index = 0
        while remaining:
            line = f'Process the separate ledger block {index} before returning the completed report.'
            if remaining <= len(line) + len(eol) * 2:
                body.append('x' * (remaining - len(eol)) + eol)
                break
            body.append(line + eol)
            remaining -= len(line) + len(eol)
            index += 1
        data = (header + ''.join(body) + tail).encode('utf-8')
        (source / 'SKILL.md').write_bytes(data)
        self.assertEqual(len(data), size or self.size)
        config['skills'][name] = {'source': relative}
        return source, data

    def catalog(self, request, **kwargs):
        evidence = [{'request': request, 'answer': ''}]
        return learning_reflection._catalog(self.config, {}, evidence, tasks=True, **kwargs)

    def test_preferred_long_skill_has_complete_tail_and_unrelated_body_is_not_loaded(self):
        wanted, data = self.make_skill('zebra-current')
        other, _ = self.make_skill('aardvark-unrelated')
        with patch.object(learning, 'read_regular', wraps=learning.read_regular) as reads:
            catalog, targets, _ = self.catalog('Check a separate output.', preferred=['zebra-current'])
        entry = catalog['zebra-current']['skills'][0]
        self.assertTrue(entry['complete'])
        self.assertEqual(entry['excerpt'], parse_frontmatter(data.decode())[1].strip())
        self.assertIn(self.anchor, entry['excerpt'])
        self.assertEqual(targets, {'zebra-current': (wanted, tree_hash(wanted))})
        self.assertFalse(catalog['aardvark-unrelated']['skills'][0]['complete'])
        self.assertNotIn(other / 'SKILL.md', [call.args[0] for call in reads.call_args_list])

    def test_exact_names_precede_other_candidates_and_total_context_is_bounded(self):
        self.make_skill('aardvark-other')
        self.make_skill('zebra-current')
        catalog, targets, _ = self.catalog('Process account ledgers using zebra-current.')
        total = sum(len(json.dumps(entry['excerpt'], ensure_ascii=False).encode())
                    for item in catalog.values() for entry in item['skills'])
        self.assertLessEqual(total, TASK_CATALOG_BODY_BYTES)
        self.assertTrue(catalog['zebra-current']['skills'][0]['complete'])
        self.assertFalse(catalog['aardvark-other']['skills'][0]['complete'])
        self.assertEqual(set(targets), {'zebra-current'})

    def test_oversized_and_protected_sources_do_not_supply_context_or_receipts(self):
        protected, data = self.make_skill('protected-rules')
        self.make_skill('oversized-rules', TASK_SKILL_BYTES + 1)
        receipts = {}
        catalog, targets, _ = self.catalog(
            'Use protected-rules and oversized-rules.', source_receipts=receipts,
            protected=lambda path, contents: path == protected / 'SKILL.md' and contents == data,
        )
        self.assertFalse(targets)
        self.assertFalse(receipts)
        for item in catalog.values():
            self.assertTrue(all(not entry.get('complete') and not entry['excerpt'] for entry in item['skills']))

    def test_tail_exclusion_and_sanitization_are_applied_to_the_full_body(self):
        source, data = self.make_skill('redact-context')
        private_value = 'synthetic-value-for-redaction'
        tail = f'\npassword: {private_value}\nProtected task at the end of the document.\n'
        (source / 'SKILL.md').write_bytes(data + tail.encode())
        catalog, _, _ = self.catalog('Use redact-context.')
        entry = catalog['redact-context']['skills'][0]
        self.assertTrue(entry['complete'])
        self.assertIn('[redacted]', entry['excerpt'])
        self.assertNotIn(private_value, entry['excerpt'])
        receipts = {}
        blocked, targets, _ = self.catalog(
            'Use redact-context.', protect_text=lambda value: 'Protected task' in value, source_receipts=receipts,
        )
        self.assertFalse(blocked['redact-context']['skills'][0]['excerpt'])
        self.assertFalse(targets)
        self.assertFalse(receipts)

    def test_project_receives_home_receipt_without_home_text(self):
        owner = {**self.config, 'automation': None, 'approval': {}}
        source, _ = self.make_skill('home-ledgers', config=owner)
        root = self.home / 'project'
        root.mkdir()
        self.config = {**self.config, 'root': root, 'scope': 'project', 'skills': {}}
        receipts = {}
        with patch('scripts.learning_home.home_configuration', return_value=owner), \
                patch.object(learning_reflection, 'holdout_resource_guard', return_value=lambda *_: False):
            catalog, targets, _ = self.catalog('Use home-ledgers.', source_receipts=receipts)
        self.assertEqual(receipts, {'home-ledgers': (source, tree_hash(source))})
        self.assertFalse(targets)
        self.assertEqual(catalog['home-ledgers']['skills'], [{'description': '', 'excerpt': '', 'complete': False}])

    def test_long_draft_preserves_bytes_outside_patch_and_judge_gets_exact_candidate(self):
        source, data = self.make_skill('current-rules', eol='\r\n')
        self.config['automation']['ab_before_apply'] = False
        replacement = self.anchor + '\nCheck the count as well.'
        lesson = {'task_evidence': [{'id': 1}]}
        no_holdout = lambda *_: False
        with patch.object(learning_reflection, 'holdout_resource_guard', return_value=no_holdout):
            record = learning_reflection._draft(
                self.config, source.name, (source, tree_hash(source)),
                {'old_text': self.anchor, 'new_text': replacement}, 'lesson-long', lesson, (),
            )
        candidate = Path(record['candidate_path'])
        expected = data.replace(self.anchor.encode(), replacement.replace('\n', '\r\n').encode(), 1)
        authored = parse_frontmatter(expected.decode())[1]
        self.assertEqual(parse_frontmatter((candidate / 'SKILL.md').read_bytes().decode())[1], authored)
        self.assertEqual((source / 'SKILL.md').read_bytes(), data)

        def judge(prompt, output, model, **kwargs):
            self.assertTrue(kwargs['text_only'])
            self.assertLess(len(prompt.encode()), 160_000)
            payload = json.loads(prompt.split('\n', 1)[1])
            file = payload['files']['SKILL.md']
            before, edit = file['before'], file['after_edit']
            self.assertEqual(before.encode(), data)
            self.assertEqual((before[:edit['start']] + edit['text'] + before[edit['end']:]).encode(), expected)
            coverage = [{**{key: change[key] for key in ('change_id', 'source_anchor', 'candidate_anchor')},
                         'verdict': 'approve', 'rationale': 'The complete test fixture supports the addition.'}
                        for change in payload['changes']]
            output.mkdir()
            write_json(output / 'response.txt', {'verdict': 'approve', 'summary': 'Checked.', 'coverage': coverage})
            return {'status': 'completed'}

        with patch('scripts.learning_experience.holdout_resource_guard', return_value=no_holdout), \
                patch.object(learning_worker, 'approved_runner', return_value=nullcontext()), \
                patch.object(learning_worker, 'run_model', side_effect=judge):
            for inferred in (False, True):
                with self.subTest(inferred=inferred):
                    receipt = learning_worker.judge_revision(
                        self.config, source.name, self.config['skills'][source.name],
                        {'codex': {'model': 'offline-fixture'}}, source, candidate, self.home / f'review-{inferred}',
                        scheduled=False, supplied_paths={'SKILL.md'}, text_only=True, task_lesson=not inferred,
                        inferred_task_lesson=inferred, metadata_stamp=record.get('metadata_stamp'),
                        intended_skill_mode=record['candidate_modes_map']['SKILL.md'],
                    )
                    self.assertEqual(receipt['verdict'], 'approve')
