"""Tests for deterministic trusted Learning script templates."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.learning_script_templates import SCRIPT_TEMPLATES, render_script_template


class LearningScriptTemplateTests(unittest.TestCase):
    def render(self, template, parameters, path='scripts/owned.py'):
        return render_script_template({'path': path, 'template': template, 'parameters': parameters})

    def run_known_template(self, result, stdin):
        environment = {'PATH': os.defpath, 'PYTHONIOENCODING': 'utf-8', 'PYTHONNOUSERSITE': '1'}
        return subprocess.run(
            [sys.executable, '-I', '-S', '-c', result['content']], input=stdin,
            text=True, capture_output=True, timeout=5, env=environment,
        )

    def test_catalog_and_byte_identical_output(self):
        self.assertEqual(('normalize-text', 'json-select', 'csv-select'), SCRIPT_TEMPLATES)
        for template, parameters in [
            ('normalize-text', ['strip', 'lower', 'collapse-whitespace']),
            ('json-select', ['name', 'status']),
            ('csv-select', ['name', 'status']),
        ]:
            with self.subTest(template=template):
                one = self.render(template, parameters)
                two = self.render(template, list(parameters))
                self.assertEqual(one, two)
                self.assertEqual(one['content'].encode('utf-8'), two['content'].encode('utf-8'))
                self.assertEqual('scripts/owned.py', one['path'])

    def test_normalize_text_applies_operations_in_order(self):
        result = self.render('normalize-text', ['strip', 'lower', 'collapse-whitespace'])
        completed = self.run_known_template(result, '  A\tB  C \n')
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual('a b c', completed.stdout)

        reversed_result = self.render('normalize-text', ['upper', 'lower'])
        completed = self.run_known_template(reversed_result, 'MiXeD')
        self.assertEqual('mixed', completed.stdout)

    def test_json_select_projects_named_fields_in_requested_order(self):
        result = self.render('json-select', ['status', 'name'])
        completed = self.run_known_template(result, '{"name":"Ada","status":"ready","extra":7}')
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual('{"status":"ready","name":"Ada"}\n', completed.stdout)
        self.assertEqual({'status': 'ready', 'name': 'Ada'}, json.loads(completed.stdout))

    def test_csv_select_keeps_requested_header_order(self):
        result = self.render('csv-select', ['status', 'name'])
        completed = self.run_known_template(result, 'name,status,extra\nAda,ready,7\n')
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual('status,name\nready,Ada\n', completed.stdout)

    def test_rejects_malformed_specs_templates_parameters_and_paths(self):
        invalid_specs = [
            None,
            {},
            {'path': 'scripts/a.py', 'template': 'json-select', 'parameters': [], 'other': 1},
            {'path': 'scripts/a.py', 'template': 'unknown', 'parameters': []},
            {'path': 'scripts/a.py', 'template': 'normalize-text', 'parameters': 'strip'},
            {'path': 'scripts/a.py', 'template': 'normalize-text', 'parameters': ['strip', 'strip']},
            {'path': 'scripts/a.py', 'template': 'normalize-text', 'parameters': ['eval("1")']},
            {'path': 'scripts/a.py', 'template': 'json-select', 'parameters': ['x', 'x']},
            {'path': 'scripts/a.py', 'template': 'json-select', 'parameters': []},
            {'path': 'scripts/a.py', 'template': 'csv-select', 'parameters': []},
            {'path': 'scripts/a.py', 'template': 'json-select', 'parameters': [3]},
            {'path': 'scripts/a.py', 'template': 'json-select', 'parameters': ['x' * 129]},
            {'path': 'scripts/a.py', 'template': 'json-select', 'parameters': ['x'] * 33},
        ]
        invalid_specs.extend(
            {'path': path, 'template': 'json-select', 'parameters': ['name']}
            for path in ['', '/scripts/a.py', 'a.py', 'scripts/../a.py', 'scripts//a.py',
                         'scripts/a.py/../b.py', 'scripts/a.PY', r'scripts\\a.py', './scripts/a.py']
        )
        for spec in invalid_specs:
            with self.subTest(spec=spec):
                with self.assertRaises(ValueError):
                    render_script_template(spec)

    def test_parameter_text_is_substituted_only_as_a_literal(self):
        marker = 'x\'); __import__("os").system("touch owned"); #'
        result = self.render('json-select', [marker])
        with tempfile.TemporaryDirectory() as directory:
            completed = subprocess.run(
                [sys.executable, '-I', '-S', '-c', result['content']], input='{}', text=True,
                capture_output=True, timeout=5,
                env={'PATH': os.defpath, 'PYTHONIOENCODING': 'utf-8', 'PYTHONNOUSERSITE': '1'},
                cwd=directory,
            )
            self.assertEqual(0, completed.returncode, completed.stderr)
            self.assertFalse((Path(directory) / 'owned').exists())
            self.assertEqual('{}\n', completed.stdout)


if __name__ == '__main__':
    unittest.main()
