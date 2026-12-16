import os
import unittest
from pathlib import Path
import tempfile
from unittest.mock import patch

from scripts import learning_macos_verification as native_runtime

from scripts import learning_worker as worker


class ValidationFingerprintTests(unittest.TestCase):
    def test_native_fingerprint_tracks_profile_and_ignores_container_settings(self):
        tests = [['python', '-m', 'unittest']]
        with patch.object(worker.sys, 'platform', 'darwin'), \
                patch.object(worker.shutil, 'which', side_effect=AssertionError), \
                patch('scripts.learning_promotion.macos_verification_fingerprint') as native:
            native.return_value = {'profile': 'one'}
            first = worker.validation_fingerprint({}, {'tests': tests}, {})
            native.assert_called_once_with(tests)
            with patch.dict(os.environ, {'SKILLCRAFT_TEST_IMAGE': 'unused'}):
                self.assertEqual(first, worker.validation_fingerprint({}, {'tests': tests}, {}))
            native.return_value = {'profile': 'two'}
            self.assertNotEqual(first, worker.validation_fingerprint({}, {'tests': tests}, {}))

    def test_environment_fingerprint_binds_stdlib_without_granting_site_packages(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            package = directory / "site-packages"
            package.mkdir()
            first = native_runtime._stdlib_hash(directory)
            (package / "dependency.py").write_text("private")
            self.assertEqual(native_runtime._stdlib_hash(directory), first)
            (directory / "module.py").write_text("new standard library source")
            self.assertNotEqual(native_runtime._stdlib_hash(directory), first)
            self.assertTrue(native_runtime._identity(directory / "missing")["unavailable"])
        dirs, _ = native_runtime._python_paths()
        self.assertNotIn(Path(native_runtime.sysconfig.get_path("purelib")).resolve(), dirs)

    def test_text_only_settings_do_not_require_a_sandbox(self):
        with patch.object(worker.sys, 'platform', 'darwin'), \
                patch('scripts.learning_promotion.macos_verification_fingerprint', side_effect=AssertionError):
            self.assertTrue(worker.validation_fingerprint({}, {}, {}))

    def test_container_fingerprint_still_includes_image_on_other_platforms(self):
        with patch.object(worker.sys, 'platform', 'linux'), \
                patch.object(worker.shutil, 'which', return_value=None), \
                patch.dict(os.environ, {'SKILLCRAFT_TEST_IMAGE': 'first'}):
            first = worker.validation_fingerprint({}, {}, {})
            os.environ['SKILLCRAFT_TEST_IMAGE'] = 'second'
            self.assertNotEqual(first, worker.validation_fingerprint({}, {}, {}))
