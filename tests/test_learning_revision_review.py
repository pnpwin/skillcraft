"""Focused tests for the fail-closed independent revision review contract."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from tests import REPO
import sys
sys.path.insert(0, str(REPO / 'plugins/skillcraft/skills/skillcraft'))
from scripts.learning_metadata import prepare_revision_stamp
from scripts.learning_revision_review import RevisionReviewError, review_revision, verify_receipt
from scripts.utils import tree_hash


def approve(request):
    return {
        'verdict': 'approve', 'summary': 'Scoped change is justified.',
        'coverage': [{
            'change_id': change['change_id'], 'verdict': 'approve',
            'source_anchor': change['source_anchor'], 'candidate_anchor': change['candidate_anchor'],
            'rationale': 'Improves clarity without weakening requirements.',
        } for change in request['changes']],
    }


class LearningRevisionReviewTest(unittest.TestCase):
    def tree(self, root, files):
        root.mkdir()
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        return root

    def test_scoped_review_withholds_mechanical_skill_change_and_binds_proof(self):
        skill = ('---\nname: fixture\ndescription: Report a synthetic fixture.\n'
                 'metadata:\n  provenance: skillcraft\n---\nUse the script.\n')
        timestamp = 1797228000
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'SKILL.md': skill, 'scripts/check.py': 'VALUE = "old"\n'})
            candidate = self.tree(root / 'candidate', {'SKILL.md': skill, 'scripts/check.py': 'VALUE = "new"\n'})
            proof = prepare_revision_stamp(source, candidate, timestamp)
            args = dict(source_hash=tree_hash(source), candidate_hash=tree_hash(candidate), policy_hash='policy')

            def reviewer(request):
                self.assertEqual(list(request['files']), ['scripts/check.py'])
                self.assertEqual({change['file'] for change in request['changes']}, {'scripts/check.py'})
                return approve(request)

            receipt = review_revision(source, candidate, metadata_stamp=proof, reviewer=reviewer, **args)
            self.assertEqual(receipt['version'], 2)
            self.assertEqual(receipt['metadata_stamp_version'], proof['version'])
            self.assertEqual(receipt['source_tree_hash'], args['source_hash'])
            self.assertEqual(receipt['candidate_tree_hash'], args['candidate_hash'])
            verify_receipt(receipt, source, candidate, metadata_stamp=proof, **args)
            with self.assertRaisesRegex(RevisionReviewError, 'binding mismatch: version'):
                verify_receipt(receipt, source, candidate, **args)
            with self.assertRaises(RevisionReviewError):
                verify_receipt(receipt, source, candidate, metadata_stamp={**proof, 'author_sha256': '0' * 64}, **args)

            forged = {**receipt, 'metadata_stamp_hash': '0' * 64}
            forged.pop('receipt_hash')
            encoded = json.dumps(forged, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
            forged['receipt_hash'] = hashlib.sha256(encoded).hexdigest()
            with self.assertRaisesRegex(RevisionReviewError, 'binding mismatch: metadata_stamp_hash'):
                verify_receipt(forged, source, candidate, metadata_stamp=proof, **args)

    def test_authored_skill_request_shows_source_timestamp_and_authored_text(self):
        skill = ('---\nname: fixture\ndescription: Report a synthetic fixture.\n'
                 'metadata:\n  provenance: skillcraft\n  updated_at: "2026-12-13T06:00:00Z"\n'
                 '---\nUse the script.\n')
        authored = skill.replace('Use the script.', 'Use the script with the checked input.')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'SKILL.md': skill})
            candidate = self.tree(root / 'candidate', {'SKILL.md': authored})
            proof = prepare_revision_stamp(source, candidate, 1797228000)

            def reviewer(request):
                self.assertEqual(request['files']['SKILL.md'], {'before': skill, 'after': authored})
                changes = request['changes']
                self.assertEqual(len(changes), 1)
                self.assertEqual(changes[0]['added'], 'Use the script with the checked input.')
                return approve(request)

            review_revision(source, candidate, metadata_stamp=proof, reviewer=reviewer,
                            source_hash=tree_hash(source), candidate_hash=tree_hash(candidate), policy_hash='policy')

    def test_review_covers_computed_markdown_addition_and_receipt_verifies(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'SKILL.md': '# Skill\n\nUse the tool.\n'})
            candidate = self.tree(root / 'candidate', {'SKILL.md': '# Skill\n\nUse the tool carefully.\n',
                                                       'notes.md': 'Extra context.\n'})
            seen = []
            def reviewer(request):
                seen.append(request)
                return approve(request)
            receipt = review_revision(source, candidate, source_hash='s1', candidate_hash='c1',
                                      policy_hash='p1', reviewer=reviewer)
            self.assertEqual(len(seen), 1)
            self.assertEqual(receipt['change_ids'], [c['change_id'] for c in seen[0]['changes']])
            self.assertEqual(len(receipt['change_ids']), 2)
            verify_receipt(receipt, source, candidate, source_hash='s1', candidate_hash='c1', policy_hash='p1')

    def test_missing_or_fabricated_coverage_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'SKILL.md': 'Before\n'})
            candidate = self.tree(root / 'candidate', {'SKILL.md': 'After\n'})
            def incomplete(request):
                result = approve(request); result['coverage'] = []; return result
            with self.assertRaisesRegex(RevisionReviewError, 'omitted'):
                review_revision(source, candidate, source_hash='s', candidate_hash='c', policy_hash='p', reviewer=incomplete)
            def wrong_anchor(request):
                result = approve(request); result['coverage'][0]['source_anchor'] = 'fabricated'; return result
            with self.assertRaisesRegex(RevisionReviewError, 'anchor mismatch'):
                review_revision(source, candidate, source_hash='s', candidate_hash='c', policy_hash='p', reviewer=wrong_anchor)

    def test_deletion_requires_explicit_manual_apply(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'SKILL.md': 'Keep this requirement.\n'})
            candidate = self.tree(root / 'candidate', {'SKILL.md': ''})
            args = dict(source_hash='s', candidate_hash='c', policy_hash='p', reviewer=approve)
            with self.assertRaisesRegex(RevisionReviewError, 'requires explicit manual apply'):
                review_revision(source, candidate, **args)

    def test_python_comment_rewrite_requires_manual_apply(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'helper.py': '# keep this note\nvalue = 1\n'})
            candidate = self.tree(root / 'candidate', {'helper.py': '# changed note\nvalue = 1\n'})
            with self.assertRaisesRegex(RevisionReviewError, 'requires explicit manual apply'):
                review_revision(source, candidate, source_hash='s', candidate_hash='c', policy_hash='p', reviewer=approve)

    def test_exact_markdown_instruction_relocation_is_presented_for_review(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            instruction = 'Always preserve the verified date and its source.'
            source = self.tree(root / 'source', {'references/old.md': f'{instruction}\n'})
            candidate = self.tree(root / 'candidate', {'references/new.md': f'{instruction}\n'})
            seen = []
            def reviewer(request):
                seen.extend(request['changes'])
                self.assertEqual({change['file'] for change in request['changes']},
                                 {'references/old.md', 'references/new.md'})
                self.assertIn(instruction, [change['removed'] for change in request['changes']])
                self.assertIn(instruction, [change['added'] for change in request['changes']])
                return approve(request)
            receipt = review_revision(source, candidate, source_hash='s', candidate_hash='c',
                                      policy_hash='p', reviewer=reviewer)
            self.assertEqual(len(seen), 2)
            verify_receipt(receipt, source, candidate, source_hash='s', candidate_hash='c', policy_hash='p')

    def test_javascript_comment_removal_requires_manual_apply(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'scripts/check.js': '// Keep the boundary check.\nreturn valid;\n'})
            candidate = self.tree(root / 'candidate', {'scripts/check.js': 'return valid;\n'})
            with self.assertRaisesRegex(RevisionReviewError, 'requires explicit manual apply'):
                review_revision(source, candidate, source_hash='s', candidate_hash='c', policy_hash='p', reviewer=approve)

    def test_markdown_fenced_python_comment_removal_is_blocked(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'guide.md': '```python\n# Keep this warning.\ncheck()\n```\n'})
            candidate = self.tree(root / 'candidate', {'guide.md': '```python\ncheck()\n```\n'})
            with self.assertRaisesRegex(RevisionReviewError, 'requires explicit manual apply'):
                review_revision(source, candidate, source_hash='s', candidate_hash='c', policy_hash='p', reviewer=approve)

    def test_duplicate_comments_are_counted_and_unparseable_python_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'notes.md': '<!-- keep -->\n<!-- keep -->\n'})
            candidate = self.tree(root / 'candidate', {'notes.md': '<!-- keep -->\n'})
            with self.assertRaisesRegex(RevisionReviewError, 'requires explicit manual apply'):
                review_revision(source, candidate, source_hash='s', candidate_hash='c', policy_hash='p', reviewer=approve)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'helper.py': 'value = 1\n'})
            candidate = self.tree(root / 'candidate', {'helper.py': 'value = (\n# keep this comment\n'})
            with self.assertRaisesRegex(RevisionReviewError, 'unparseable comment syntax'):
                review_revision(source, candidate, source_hash='s', candidate_hash='c', policy_hash='p', reviewer=approve)

    def test_receipt_is_bound_to_tree_hashes_policy_and_integrity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'SKILL.md': 'Old\n'})
            candidate = self.tree(root / 'candidate', {'SKILL.md': 'New\n'})
            receipt = review_revision(source, candidate, source_hash='s', candidate_hash='c', policy_hash='p', reviewer=approve)
            verify_receipt(receipt, source, candidate, source_hash='s', candidate_hash='c', policy_hash='p')
            with self.assertRaisesRegex(RevisionReviewError, 'binding mismatch: policy_hash'):
                verify_receipt(receipt, source, candidate, source_hash='s', candidate_hash='c', policy_hash='changed')
            candidate.joinpath('SKILL.md').write_text('Tampered\n', encoding='utf-8')
            with self.assertRaisesRegex(RevisionReviewError, 'candidate_tree_hash'):
                verify_receipt(receipt, source, candidate, source_hash='s', candidate_hash='c', policy_hash='p')
            candidate.joinpath('SKILL.md').write_text('New\n', encoding='utf-8')
            receipt['review']['summary'] = 'forged'
            with self.assertRaisesRegex(RevisionReviewError, 'integrity check failed'):
                verify_receipt(receipt, source, candidate, source_hash='s', candidate_hash='c', policy_hash='p')

    def test_no_change_is_deterministic_without_model(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.tree(root / 'source', {'SKILL.md': 'Same\n'})
            candidate = self.tree(root / 'candidate', {'SKILL.md': 'Same\n'})
            def should_not_run(_):
                self.fail('no-op diff should not call reviewer')
            receipt = review_revision(source, candidate, source_hash='s', candidate_hash='c', policy_hash='p', reviewer=should_not_run)
            self.assertEqual(receipt['review']['coverage'], [])
            verify_receipt(receipt, source, candidate, source_hash='s', candidate_hash='c', policy_hash='p')


if __name__ == '__main__':
    unittest.main()
