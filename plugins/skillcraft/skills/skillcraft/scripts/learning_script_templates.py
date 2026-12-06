"""Deterministic renderer for the small set of trusted Learning script templates."""

from pathlib import PurePosixPath


SCRIPT_TEMPLATES = ('normalize-text', 'json-select', 'csv-select')

_MAX_PARAMETERS = 32
_MAX_PARAMETER_LENGTH = 128
_NORMALIZE_OPERATIONS = frozenset({'strip', 'lower', 'upper', 'collapse-whitespace'})


def _validate_path(path):
    if not isinstance(path, str) or not path or '\\' in path:
        raise ValueError('Template path must be a canonical relative .py path under scripts/')
    parsed = PurePosixPath(path)
    if (parsed.is_absolute() or parsed.as_posix() != path or len(parsed.parts) < 2
            or parsed.parts[0] != 'scripts' or any(part in {'', '.', '..'} for part in parsed.parts)
            or parsed.suffix != '.py'):
        raise ValueError('Template path must be a canonical relative .py path under scripts/')
    return path


def _validate_parameters(parameters):
    if not isinstance(parameters, list) or len(parameters) > _MAX_PARAMETERS:
        raise ValueError('Template parameters must be a bounded list of strings')
    if any(not isinstance(item, str) or not item or len(item) > _MAX_PARAMETER_LENGTH for item in parameters):
        raise ValueError('Template parameters must be nonempty bounded strings')
    if len(set(parameters)) != len(parameters):
        raise ValueError('Template parameters cannot contain duplicates')
    return parameters


def _render_normalize(operations):
    if any(operation not in _NORMALIZE_OPERATIONS for operation in operations):
        raise ValueError('normalize-text supports only strip, lower, upper, and collapse-whitespace')
    lines = ['import sys', '', 'text = sys.stdin.read()']
    for operation in operations:
        if operation == 'strip':
            lines.append('text = text.strip()')
        elif operation == 'lower':
            lines.append('text = text.lower()')
        elif operation == 'upper':
            lines.append('text = text.upper()')
        else:
            lines.append("text = ' '.join(text.split())")
    lines.extend(['sys.stdout.write(text)', ''])
    return '\n'.join(lines)


def _render_json_select(fields):
    if not fields:
        raise ValueError('json-select needs at least one field')
    literal_fields = repr(fields)
    return '\n'.join([
        'import json',
        'import sys',
        '',
        'record = json.load(sys.stdin)',
        'if not isinstance(record, dict):',
        "    raise SystemExit('expected a JSON object')",
        f'projected = {{field: record[field] for field in {literal_fields} if field in record}}',
        "json.dump(projected, sys.stdout, ensure_ascii=False, separators=(',', ':'))",
        "sys.stdout.write('\\n')",
        '',
    ])


def _render_csv_select(fields):
    if not fields:
        raise ValueError('csv-select needs at least one field')
    literal_fields = repr(fields)
    return '\n'.join([
        'import csv',
        'import sys',
        '',
        'reader = csv.DictReader(sys.stdin)',
        f'fields = {literal_fields}',
        'if reader.fieldnames is None or any(field not in reader.fieldnames for field in fields):',
        "    raise SystemExit('requested CSV field is missing')",
        'writer = csv.DictWriter(sys.stdout, fieldnames=fields, lineterminator="\\n")',
        'writer.writeheader()',
        'for row in reader:',
        '    writer.writerow({field: row.get(field, "") for field in fields})',
        '',
    ])


def render_script_template(spec):
    """Render a validated template spec as UTF-8 Python source without executing it."""
    if not isinstance(spec, dict) or set(spec) != {'path', 'template', 'parameters'}:
        raise ValueError('Template spec must contain exactly path, template, and parameters')
    path = _validate_path(spec['path'])
    template = spec['template']
    if not isinstance(template, str) or template not in SCRIPT_TEMPLATES:
        raise ValueError('Unsupported script template')
    parameters = _validate_parameters(spec['parameters'])
    if template == 'normalize-text':
        content = _render_normalize(parameters)
    elif template == 'json-select':
        content = _render_json_select(parameters)
    else:
        content = _render_csv_select(parameters)
    return {'path': path, 'content': content}
