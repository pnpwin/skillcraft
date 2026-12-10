import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from scripts.learning_artifact_windows import (
    close_window,
    open_window,
    read_epoch,
    proof_epoch_is_current,
    window_transaction,
)


class ArtifactWindowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.shared_config = {'state': Path(self.temp.name)}

    def register(self, key, paths):
        with window_transaction(self.shared_config) as ledger:
            self.assertIsNotNone(ledger)
            return open_window(ledger, key, paths, epoch=read_epoch(self.shared_config))

    def test_overlap_conflicts_both_open_turns_and_any_matching_path(self):
        self.assertTrue(self.register('turn-a', ['notes/one.md', 'notes/two.md']))
        self.assertTrue(self.register('turn-b', ['other.md', 'notes/two.md']))

        with window_transaction(self.shared_config) as ledger:
            self.assertFalse(close_window(ledger, 'turn-a', epoch='initial'))
            self.assertFalse(close_window(ledger, 'turn-b', epoch='initial'))

    def test_closed_turn_does_not_conflict_with_later_registration(self):
        self.assertTrue(self.register('turn-a', ['a:b']))
        with window_transaction(self.shared_config) as ledger:
            self.assertTrue(close_window(ledger, 'turn-a', epoch='initial'))

        self.assertTrue(self.register('turn-b', ['a:b']))
        with window_transaction(self.shared_config) as ledger:
            self.assertTrue(close_window(ledger, 'turn-b', epoch='initial'))

    def test_replay_does_not_reopen_or_replace_closed_marker(self):
        self.assertTrue(self.register('same-turn', ['notes.md']))
        with window_transaction(self.shared_config) as ledger:
            self.assertTrue(close_window(ledger, 'same-turn', epoch='initial'))

        with window_transaction(self.shared_config) as ledger:
            self.assertFalse(open_window(ledger, 'same-turn', ['new.md'], epoch='initial'))
            self.assertFalse(close_window(ledger, 'same-turn', epoch='initial'))

        self.assertTrue(self.register('later-turn', ['new.md']))

    def test_paths_use_conservative_unicode_and_case_aliases(self):
        self.assertTrue(self.register('turn-a', ['Résumé/Plan.md']))
        self.assertTrue(self.register('turn-b', ['re\u0301sume\u0301/plan.MD']))
        with window_transaction(self.shared_config) as ledger:
            self.assertFalse(close_window(ledger, 'turn-a', epoch='initial'))
            self.assertFalse(close_window(ledger, 'turn-b', epoch='initial'))

    def test_symlink_database_fails_closed(self):
        database = Path(self.temp.name) / 'artifact-windows.sqlite'
        target = Path(self.temp.name) / 'elsewhere.sqlite'
        target.touch()
        database.symlink_to(target)
        with window_transaction(self.shared_config) as ledger:
            self.assertIsNone(ledger)

    def test_proof_rejects_an_unwritable_marker_directory(self):
        self.assertTrue(self.register('known-turn', ['notes.md']))
        with patch('scripts.learning_artifact_windows.os.access', return_value=False):
            with self.assertRaises(ValueError):
                proof_epoch_is_current(self.shared_config, 'initial')

    def test_lock_unavailable_yields_none(self):
        with window_transaction(self.shared_config) as first:
            self.assertIsNotNone(first)
            with window_transaction(self.shared_config) as second:
                self.assertIsNone(second)


if __name__ == '__main__':
    unittest.main()
