"""Write portable Learning metadata before the candidate is verified."""

from datetime import datetime, timezone
import json
import stat

from scripts.utils import FRONTMATTER, parse_frontmatter
from scripts.yaml_dependency import yaml


PROVENANCE = 'skillcraft'


def timestamp_text(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace('+00:00', 'Z')


def _edit_mapping(header, edits, newline):
    """Edit only the managed YAML scalars, preserving surrounding source text."""
    root = yaml.compose(header, Loader=yaml.SafeLoader)
    if not isinstance(root, yaml.MappingNode):
        return header
    entry = next(((key, value) for key, value in root.value if key.value == 'metadata'), None)
    if entry is None:
        if root.flow_style:
            fields = ', '.join(f'{key}: {value}' for key, value in edits.items())
            index = root.value[0][0].start_mark.index if root.value else root.end_mark.index - 1
            separator = ', ' if root.value else ''
            return header[:index] + 'metadata: {' + fields + '}' + separator + header[index:]
        fields = newline.join(f'  {key}: {value}' for key, value in edits.items())
        block = 'metadata:' + newline + fields
        end = root.end_mark.index
        if end < len(header):
            return header[:end] + block + newline + header[end:]
        return header + newline + block

    key, node = entry
    if not isinstance(node, yaml.MappingNode) or node.start_mark.index < key.end_mark.index:
        return header
    replacements = []
    keys = {key.value: value for key, value in node.value}
    missing = {key: value for key, value in edits.items() if key not in keys}
    for key in edits.keys() & keys.keys():
        value = keys[key]
        start, end = value.start_mark.index, value.end_mark.index
        if start < node.start_mark.index or end > node.end_mark.index:
            return header
        suffix = newline if header[start:end].endswith('\n') else ''
        replacements.append((start, end, edits[key] + suffix))
    if missing:
        if node.flow_style:
            index = node.value[0][0].start_mark.index if keys else node.end_mark.index - 1
            fields = ', '.join(f'{key}: {value}' for key, value in missing.items())
            replacements.append((index, index, fields + (', ' if keys else '')))
        else:
            first = node.value[0][0].start_mark
            index = first.index - first.column
            indent = ' ' * first.column
            fields = ''.join(f'{indent}{key}: {value}{newline}' for key, value in missing.items())
            replacements.append((index, index, fields))
    for start, end, value in sorted(replacements, reverse=True):
        header = header[:start] + value + header[end:]
    return header


def stamp_skill(text, timestamp, *, original=None):
    """Return a stamped new skill or an actual revision of a SkillCraft skill."""
    match = FRONTMATTER.match(text)
    if match is None or original == text:
        return text
    try:
        data, _ = parse_frontmatter(text, required=True)
        metadata = data.get('metadata', {})
        if not isinstance(metadata, dict) or metadata.get('provenance', PROVENANCE) != PROVENANCE:
            return text
        timestamp = timestamp_text(timestamp)
        if original is None:
            fields = {key: value for key, value in {'provenance': PROVENANCE, 'created_at': timestamp}.items()
                      if key not in metadata}
        else:
            before, _ = parse_frontmatter(original, required=True)
            prior = before.get('metadata')
            if not isinstance(prior, dict) or prior.get('provenance') != PROVENANCE:
                return text
            fields = {'provenance': PROVENANCE, 'updated_at': timestamp}
            if isinstance(prior.get('created_at'), str):
                fields['created_at'] = prior['created_at']
            fields = {key: value for key, value in fields.items() if metadata.get(key) != value}
        if not fields:
            return text
        edits = {key: PROVENANCE if key == 'provenance' else json.dumps(value, ensure_ascii=False)
                 for key, value in fields.items()}
        newline = '\r\n' if text.startswith('---\r\n') else '\n'
        header = _edit_mapping(match[1], edits, newline)
        stamped = text[:match.start(1)] + header + text[match.end(1):]
        parsed, _ = parse_frontmatter(stamped, required=True)
        if parsed == {**data, 'metadata': {**metadata, **fields}}:
            return stamped
    except ValueError:
        # Leave malformed or unsupported YAML for the normal validation path.
        pass
    return text


def write_stamp(path, timestamp, *, original=None):
    """Update a private snapshot without altering its file mode."""
    try:
        text = path.read_bytes().decode('utf-8')
        before = original.read_bytes().decode('utf-8') if original else None
    except UnicodeDecodeError:
        return None
    stamped = stamp_skill(text, timestamp, original=before)
    if stamped == text:
        return None
    mode = stat.S_IMODE(path.stat().st_mode)
    read_only = not (mode & stat.S_IWUSR)
    if read_only:
        path.chmod(mode | stat.S_IWUSR)
    try:
        path.write_bytes(stamped.encode('utf-8'))
    finally:
        if read_only:
            path.chmod(mode)
    return stamped
