"""Count repeated work inside one fresh Learning approval check."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import learning, learning_automation, learning_defaults as defaults
from scripts import learning_scheduler as scheduler
from scripts.utils import write_json


class AdmissionCostTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.dict(os.environ, {learning.INTERNAL: '0'}))
        self.settings = self.home / defaults.PREFERENCES
        self.settings.parent.mkdir(parents=True, mode=0o700)
        self.settings.write_text('{}')
        self.project = self.home / 'work'
        self.project.mkdir()
        policy = learning_automation.automatic_policy('project', 'opencode', 'local/demo')
        policy['automation'].update(auto_apply=False, ab_before_apply=False)
        write_json(self.project / learning.CONFIG, policy)
        approved = learning.config_for(self.project, enrolling=True)
        write_json(approved['state'] / 'enabled', learning.approval_record(approved))
        self.current = learning.config_for(self.project)

    def test_exact_policy_does_not_consult_fallback_roots(self):
        with patch.object(Path, 'home') as fallback:
            root, snapshot, managed = learning.learning_policy_source(self.project, allow_defaults=True)
        self.assertEqual(root, self.project)
        self.assertFalse(managed)
        self.assertEqual(snapshot[0], (self.project / learning.CONFIG).read_bytes())
        fallback.assert_not_called()

    def test_owner_walk_takes_one_fresh_metadata_sample_per_directory(self):
        calls = []

        def watch(function):
            def observed(path, *args, **kwargs):
                calls.append(os.fspath(path))
                return function(path, *args, **kwargs)
            return observed

        with patch.object(os, 'stat', watch(os.stat)), patch.object(os, 'lstat', watch(os.lstat)):
            defaults._owner_file(self.settings, owner_root=self.home)
        for directory in (self.home, self.settings.parent.parent, self.settings.parent):
            self.assertEqual(calls.count(str(directory)), 1, directory.name)
        self.settings.parent.chmod(0o777)
        with self.assertRaises(ValueError):
            defaults.preferences()
        self.settings.parent.chmod(0o700)
        self.assertEqual(defaults.preferences(), {})

    def test_preferences_start_with_the_known_relative_path_and_reread_the_leaf(self):
        with patch.object(Path, 'relative_to', side_effect=AssertionError('rebuilding the preferences path')):
            self.assertEqual(defaults.preferences(), {})
            self.settings.write_text('{"enabled":false}')
            self.assertEqual(defaults.preferences(), {'enabled': False})

    def test_owner_file_rejects_a_parent_step_before_reading(self):
        with self.assertRaises(ValueError):
            defaults._owner_file(self.settings.parent / '..' / 'other')

    def test_whole_snapshots_skip_buffering_but_bounded_reads_still_enforce_the_limit(self):
        path = self.home / 'snapshot'
        data = bytes(range(256)) * 1024 + b'end'
        path.write_bytes(data)
        path.chmod(0o600)
        with patch.object(os, 'fdopen', wraps=os.fdopen) as opened:
            self.assertEqual(learning.read_regular(path), (data, 0o600))
            self.assertEqual(opened.call_args.kwargs.get('buffering'), 0)
            self.assertEqual(learning.read_regular(path, max_bytes=len(data)), (data, 0o600))
            self.assertNotEqual(opened.call_args.kwargs.get('buffering'), 0)
            self.assertIsNone(learning.read_regular(path, max_bytes=len(data) - 1))
        path.write_bytes(b'')
        self.assertEqual(learning.read_regular(path), (b'', 0o600))

    def test_direct_home_does_not_build_ancestors_but_descendants_check_project_boundaries(self):
        policy = learning_automation.automatic_policy('home', 'opencode', 'local/demo')
        policy['automation'].update(auto_apply=False, ab_before_apply=False)
        write_json(self.home / learning.CONFIG, policy)
        approved = learning.config_for(self.home, enrolling=True)
        write_json(approved['state'] / 'enabled', learning.approval_record(approved))
        child = self.home / 'child'
        child.mkdir()
        with patch.object(learning, 'has_project_boundary', wraps=learning.has_project_boundary) as boundary:
            self.assertEqual(learning.config_for(self.home, _clock_only=True)['root'], self.home)
            boundary.assert_not_called()
            self.assertEqual(learning.config_for(child, _clock_only=True)['root'], self.home)
            boundary.assert_called_once_with(child, self.home)
            (child / '.git').mkdir()
            self.assertIsNone(learning.config_for(child, _clock_only=True))

    def test_absent_preferences_do_not_validate_an_empty_policy_or_mask_io_errors(self):
        self.settings.unlink()
        with patch.object(learning_automation, 'permission_settings') as validate:
            self.assertEqual(defaults.preferences(), {})
            validate.assert_not_called()
        with patch.object(Path, 'lstat', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                defaults.preferences()
        self.settings.write_text('{"enabled":false}')
        self.assertFalse(scheduler.launch_approved(self.current, scheduled=False))

    def test_opt_out_and_new_owner_path_take_effect_on_next_check(self):
        def permitted():
            return scheduler.launch_approved(self.current, scheduled=False)

        self.settings.write_text('{"enabled":true }')
        self.assertTrue(permitted())
        before = self.settings.stat()
        self.settings.write_text('{"enabled":false}')
        os.utime(self.settings, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.settings.stat().st_size, before.st_size)
        self.assertFalse(permitted())
        self.settings.write_text(json.dumps({'enabled': True}))
        self.assertTrue(permitted())
        original = self.settings.parent
        other = original.with_name('relocated')
        original.rename(other)
        original.symlink_to(other, target_is_directory=True)
        self.assertFalse(permitted())
        original.unlink()
        other.rename(original)
        self.assertTrue(permitted())
