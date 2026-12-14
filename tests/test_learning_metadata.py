from base64 import b64encode
import hashlib
import json
from pathlib import Path
import stat
import tempfile
import unittest

from scripts.learning_metadata import author_skill_bytes, prepare_revision_stamp, revision_needs_stamp, timestamp_text
from scripts.utils import parse_frontmatter


START = b'---\nname: sample\ndescription: A sample skill\n'
OWNED = b'metadata:\n  provenance: skillcraft\n  owner: team\n'
END = b'---\n# Instructions\n'
STAMP = json.dumps(timestamp_text(2000)).encode()


class LearningMetadata(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.source = root / 'source'
        self.candidate = root / 'candidate'
        self.source.mkdir()
        self.candidate.mkdir()
        self.source_skill = self.source / 'SKILL.md'
        self.candidate_skill = self.candidate / 'SKILL.md'

    def write_skills(self, source, candidate=None):
        self.source_skill.write_bytes(source)
        self.candidate_skill.write_bytes(source if candidate is None else candidate)

    def assert_stamp(self, author, expected):
        proof = prepare_revision_stamp(self.source, self.candidate, 2000)
        self.assertIsInstance(proof, dict)
        actual = self.candidate_skill.read_bytes()
        self.assertEqual(actual, expected)
        self.assertEqual(author_skill_bytes(self.source_skill.read_bytes(), actual, proof), author)
        self.assertEqual(proof['author_sha256'], hashlib.sha256(author).hexdigest())
        self.assertNotIn(timestamp_text(2000), json.dumps(proof))
        return proof

    def test_resource_only_stamp_preserves_crlf_comment_document_end_and_mode(self):
        doc_end = b'... # document end\n'
        metadata = b'metadata: # keep\n  provenance: skillcraft\n  owner: Caf\xc3\xa9 # keep\n'
        author = (START + metadata + doc_end + END).replace(b'\n', b'\r\n')
        expected = author.replace(b'  provenance:', b'  updated_at: ' + STAMP + b'\r\n  provenance:')
        self.write_skills(author)
        for root, content in ((self.source, b'Before'), (self.candidate, b'After')):
            (root / 'resource.md').write_bytes(content)
        self.source_skill.chmod(0o444)
        self.candidate_skill.chmod(0o444)
        self.assertTrue(revision_needs_stamp(self.source, self.candidate))
        self.assert_stamp(author, expected)
        self.assertEqual(stat.S_IMODE(self.candidate_skill.stat().st_mode), 0o444)
        self.assertEqual(self.source_skill.read_bytes(), author)
        self.assertEqual((self.candidate / 'resource.md').read_bytes(), b'After')

    def test_authored_metadata_edits_and_inline_comment_are_preserved(self):
        source = START + b'metadata: {provenance: skillcraft, created_at: old}\n' + END
        author = START + b'metadata: {owner: new, provenance: revised, updated_at: bogus} # keep\n' + END
        self.write_skills(source, author)
        expected = author.replace(b'bogus', STAMP)
        self.assert_stamp(author, expected)
        data, _ = parse_frontmatter(expected.decode(), required=True)
        self.assertEqual(data['metadata'], {'owner': 'new', 'provenance': 'revised',
                                            'updated_at': timestamp_text(2000)})

    def test_timestamp_only_changes_do_not_get_stamped(self):
        first = b'  updated_at: "old"\n'
        last = b'  updated_at: newer\n'
        inline = b'metadata: {provenance: skillcraft, owner: team}\n'
        inline_last = b'metadata: {provenance: skillcraft, owner: team, updated_at: newer}\n'
        for before, after in ((OWNED + first, OWNED + last),
                              (OWNED, OWNED + last),
                              (OWNED + last, OWNED),
                              (OWNED + last, OWNED.replace(b'  owner:', first + b'  owner:')),
                              (inline, inline_last)):
            with self.subTest(before=before, after=after):
                author = START + after + END
                self.write_skills(START + before + END, author)
                self.assertFalse(revision_needs_stamp(self.source, self.candidate))
                self.assertIsNone(prepare_revision_stamp(self.source, self.candidate, 2000))
                self.assertEqual(self.candidate_skill.read_bytes(), START + before + END)

    def test_mode_only_revision_and_sealed_mode_override(self):
        author = START + OWNED + END
        self.write_skills(author)
        self.source_skill.chmod(0o644)
        self.candidate_skill.chmod(0o444)
        self.assertTrue(revision_needs_stamp(self.source, self.candidate))
        self.assertFalse(revision_needs_stamp(self.source, self.candidate, modes_changed=False))
        self.assert_stamp(author, author.replace(b'  provenance:', b'  updated_at: ' + STAMP + b'\n  provenance:'))

    def test_comment_between_timestamp_key_and_value_is_an_author_edit(self):
        source = START + OWNED + b'  updated_at: old\n' + END
        author = source.replace(b'updated_at: old', b'updated_at: # keep this\n    old')
        self.write_skills(source, author)
        expected = author.replace(b'    old', b'    ' + STAMP)
        self.assert_stamp(author, expected)

    def test_carriage_return_only_source_is_owned_but_cannot_be_stamped(self):
        source = (START + OWNED + END).replace(b'\n', b'\r')
        self.write_skills(source)
        (self.candidate / 'reference.md').write_bytes(b'changed\n')
        self.assertTrue(revision_needs_stamp(self.source, self.candidate))
        with self.assertRaises(ValueError):
            prepare_revision_stamp(self.source, self.candidate, 2000)
        self.assertEqual(self.candidate_skill.read_bytes(), source)

    def test_foreign_source_and_unchanged_owned_source(self):
        for source, author in ((START + OWNED.replace(b'skillcraft', b'foreign') + END, START + OWNED + END),
                               (START + OWNED + END, START + OWNED + END)):
            with self.subTest(source=source):
                self.write_skills(source, author)
                self.assertFalse(revision_needs_stamp(self.source, self.candidate))
                self.assertIsNone(prepare_revision_stamp(self.source, self.candidate, 2000))
                self.assertEqual(self.candidate_skill.read_bytes(), author)

    def test_proof_rejects_tampering_and_legacy_passes_through(self):
        source = START + OWNED + END
        author = source.replace(b'Instructions', b'New directions')
        expected = author.replace(b'  provenance:', b'  updated_at: ' + STAMP + b'\n  provenance:')
        self.write_skills(source, author)
        proof = self.assert_stamp(author, expected)
        for invalid in ({}, {**proof, 'length': -1}, {**proof, 'original': '!'},
                        {**proof, 'offset': 0}, {**proof, 'author_sha256': '0' * 64},
                        {**proof, 'timestamp_sha256': '0' * 64}):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, 'candidate_metadata_stamp_invalid'):
                    author_skill_bytes(source, expected, invalid)
        with self.assertRaisesRegex(ValueError, 'candidate_metadata_stamp_invalid'):
            author_skill_bytes(source, expected.replace(b'New directions', b'Bad directions'), proof)
        forged_author = expected.replace(b'New directions', b'Bad directions')
        forged = {
            **proof, 'offset': expected.index(b'New directions'), 'length': 3,
            'original': b64encode(b'Bad').decode(),
            'author_sha256': hashlib.sha256(forged_author).hexdigest(),
        }
        with self.assertRaisesRegex(ValueError, 'candidate_metadata_stamp_invalid'):
            author_skill_bytes(source, expected, forged)
        for legacy in (None, True, False):
            self.assertEqual(author_skill_bytes(source, expected, legacy), expected)

    def test_unsupported_value_fails_without_modifying_candidate(self):
        source = START + OWNED + END
        for value in (b'&stamp old', b'|-\n    old', b'!!str old'):
            with self.subTest(value=value):
                author = START + OWNED + b'  updated_at: ' + value + b'\n' + END
                self.write_skills(source, author.replace(b'Instructions', b'New directions'))
                author = self.candidate_skill.read_bytes()
                with self.assertRaisesRegex(ValueError, 'candidate_metadata_stamp_unsupported'):
                    prepare_revision_stamp(self.source, self.candidate, 2000)
                self.assertEqual(self.candidate_skill.read_bytes(), author)

    def test_canonical_author_timestamp_has_an_empty_splice_proof(self):
        source = START + OWNED + END
        author = START + OWNED + b'  updated_at: ' + STAMP + b'\n' + END.replace(b'Instructions', b'Revised')
        self.write_skills(source, author)
        proof = self.assert_stamp(author, author)
        self.assertEqual(proof['length'], 0)
        self.assertEqual(proof['original'], '')
        with self.assertRaisesRegex(ValueError, 'candidate_metadata_stamp_invalid'):
            author_skill_bytes(source, author, proof, prepared_at=3000)
        already_stamped = START + OWNED + b'  updated_at: ' + STAMP + b'\n' + END
        with self.assertRaisesRegex(ValueError, 'candidate_metadata_stamp_invalid'):
            author_skill_bytes(already_stamped, author, proof)

    def test_substantive_revision_refreshes_an_identical_source_timestamp(self):
        source = START + OWNED + b'  updated_at: ' + STAMP + b'\n' + END
        author = source.replace(b'Instructions', b'Revised')
        self.write_skills(source, author)
        expected = author.replace(STAMP, json.dumps(timestamp_text(2000.000001)).encode())
        self.assert_stamp(author, expected)
