"""Write portable Learning metadata before the candidate is verified."""

from base64 import b64decode, b64encode
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import stat

from scripts.learning_promotion import tree_modes
from scripts.utils import FRONTMATTER, parse_frontmatter
from scripts.yaml_dependency import yaml


PROVENANCE = 'skillcraft'
_INVALID_PROOF = 'candidate_metadata_stamp_invalid: updated_at proof does not match the snapshot'
_UNSUPPORTED_STAMP = 'candidate_metadata_stamp_unsupported: cannot update metadata.updated_at without rewriting YAML'


def timestamp_text(timestamp):
    return _utc_text(datetime.fromtimestamp(timestamp, timezone.utc))


def _utc_text(instant):
    return instant.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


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
    _write_bytes(path, stamped.encode('utf-8'))
    return stamped


def _write_bytes(path, content):
    mode = stat.S_IMODE(path.stat().st_mode)
    read_only = not (mode & stat.S_IWUSR)
    if read_only:
        path.chmod(mode | stat.S_IWUSR)
    try:
        path.write_bytes(content)
    finally:
        if read_only or stat.S_IMODE(path.stat().st_mode) != mode:
            path.chmod(mode)


def _pair(mapping, field):
    if isinstance(mapping, yaml.MappingNode):
        return next(((key, value) for key, value in mapping.value
                     if isinstance(key, yaml.ScalarNode) and key.value == field), (None, None))
    return None, None


def _stamp_revision(raw, timestamp):
    text = raw.decode('utf-8')
    data, _ = parse_frontmatter(text, required=True)
    metadata = data.get('metadata', {})
    if not isinstance(metadata, dict):
        raise ValueError(_UNSUPPORTED_STAMP)
    match = FRONTMATTER.match(text)
    header = match[1]
    root = yaml.compose(header, Loader=yaml.SafeLoader)
    metadata_key, mapping = _pair(root, 'metadata')
    if mapping is not None and (not isinstance(mapping, yaml.MappingNode)
                                or mapping.start_mark.index < metadata_key.end_mark.index):
        raise ValueError(_UNSUPPORTED_STAMP)
    key, value = _pair(mapping, 'updated_at')
    quoted = json.dumps(timestamp)
    if value is None:
        newline = '\r\n' if text.startswith('---\r\n') else '\n'
        edited = _edit_mapping(header, {'updated_at': quoted}, newline)
    else:
        start, end = value.start_mark.index, value.end_mark.index
        # A scalar token excludes decorations such as anchors and explicit tags.
        # The complete value must occupy one line so replacement preserves comments.
        scalar = isinstance(value, yaml.ScalarNode) and value.start_mark.line == value.end_mark.line
        plain_value = start == end or any(
            isinstance(token, yaml.tokens.ScalarToken)
            and (token.start_mark.index, token.end_mark.index) == (start, end)
            for token in yaml.scan(header, Loader=yaml.SafeLoader)
        )
        if not (scalar and plain_value and start >= key.end_mark.index):
            raise ValueError(_UNSUPPORTED_STAMP)
        space = ' ' if start == end else ''
        edited = header[:start] + space + quoted + header[end:]
    stamped = text[:match.start(1)] + edited + text[match.end(1):]
    parsed, _ = parse_frontmatter(stamped, required=True)
    if parsed != {**data, 'metadata': {**metadata, 'updated_at': timestamp}}:
        raise ValueError(_UNSUPPORTED_STAMP)
    return stamped.encode('utf-8')


def _owned(raw):
    try:
        text = raw.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        data, _ = parse_frontmatter(text, required=True)
    except ValueError:
        # Older manually staged skills can lack valid frontmatter altogether.
        return False
    metadata = data.get('metadata')
    return isinstance(metadata, dict) and metadata.get('provenance') == PROVENANCE


def _resources(root):
    resources = {}
    for path in root.rglob('*'):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'Unsupported filesystem entry: {path}')
        relative = path.relative_to(root)
        if relative != Path('SKILL.md'):
            resources[relative] = path
    return resources


def _has_resource_changes(source, candidate):
    before, after = _resources(source), _resources(candidate)
    return (before.keys() != after.keys()
            or any(before[relative].read_bytes() != after[relative].read_bytes() for relative in before))


def _without_updated_at(raw):
    """Project a standalone authored field in a noncanonical insertion position."""
    text = raw.decode('utf-8')
    match = FRONTMATTER.match(text)
    header = match[1]
    root = yaml.compose(header, Loader=yaml.SafeLoader)
    _, mapping = _pair(root, 'metadata')
    key, value = _pair(mapping, 'updated_at')
    if key is None or key.start_mark.line != value.end_mark.line:
        return []
    start, end = key.start_mark.index, value.end_mark.index
    bounds = []
    if mapping.flow_style:
        before = re.search(r',[ \t]*\Z', header[:start])
        after = re.match(r'[ \t]*,[ \t]*', header[end:])
        if before:
            bounds.append((before.start(), end))
        if after:
            bounds.append((start, end + after.end()))
        if not bounds:
            bounds.append((start, end))
    else:
        line_start = start - key.start_mark.column
        line_end = re.match(r'[ \t]*(?:\r?\n|\Z)', header[end:])
        if not header[line_start:start].strip() and line_end:
            end += line_end.end()
            if end == len(header) and line_start and not line_end.group().endswith('\n'):
                # The delimiter's own preceding newline stays outside the header.
                line_start -= 2 if header[:line_start].endswith('\r\n') else 1
            bounds.append((line_start, end))
    return [(text[:match.start(1) + start] + text[match.start(1) + end:]).encode('utf-8')
            for start, end in bounds]


def _needs_stamp(source, candidate, before, after, modes_changed):
    if modes_changed is None:
        modes_changed = tree_modes(source) != tree_modes(candidate)
    if modes_changed or _has_resource_changes(source, candidate):
        return True
    if before == after:
        return False
    marker = timestamp_text(0)
    if _stamp_revision(before, marker) == _stamp_revision(after, marker):
        return False
    before_variants = {before, *_without_updated_at(before)}
    after_variants = {after, *_without_updated_at(after)}
    return before_variants.isdisjoint(after_variants)


def revision_needs_stamp(source: Path, candidate: Path, *, modes_changed: bool | None = None) -> bool:
    """Identify substantive changes using intended modes when a snapshot is sealed."""
    before = (source / 'SKILL.md').read_bytes()
    after = (candidate / 'SKILL.md').read_bytes()
    return _owned(before) and _needs_stamp(source, candidate, before, after, modes_changed)


def _proof(author, stamped, timestamp):
    offset = 0
    length = min(len(author), len(stamped))
    while offset < length and author[offset] == stamped[offset]:
        offset += 1
    tail = 0
    while tail < length - offset and author[-tail - 1] == stamped[-tail - 1]:
        tail += 1
    return {'version': 1, 'offset': offset, 'length': len(stamped) - offset - tail,
            'original': b64encode(author[offset:len(author) - tail]).decode('ascii'),
            'author_sha256': hashlib.sha256(author).hexdigest(),
            'timestamp_sha256': hashlib.sha256(timestamp.encode('ascii')).hexdigest()}


def _prior_timestamp(source):
    text = source.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
    data, _ = parse_frontmatter(text, required=True)
    prior = data['metadata'].get('updated_at')
    if isinstance(prior, str):
        try:
            return datetime.fromisoformat(prior[:-1] + '+00:00' if prior.endswith('Z') else prior)
        except ValueError:
            return None
    return prior


def _revision_timestamp(source, timestamp):
    instant = datetime.fromtimestamp(timestamp, timezone.utc)
    if _prior_timestamp(source) == instant:
        instant += timedelta(microseconds=1)
    return _utc_text(instant)


def prepare_revision_stamp(source: Path, candidate: Path, timestamp: float) -> dict | None:
    """Stamp the copied candidate and return the exact reversible raw-byte edit."""
    before = (source / 'SKILL.md').read_bytes()
    path = candidate / 'SKILL.md'
    author = path.read_bytes()
    if not _owned(before):
        return None
    if not _needs_stamp(source, candidate, before, author, None):
        if before != author:
            _write_bytes(path, before)
        return None
    prepared = _revision_timestamp(before, timestamp)
    stamped = _stamp_revision(author, prepared)
    if stamped != author:
        _write_bytes(path, stamped)
    return _proof(author, stamped, prepared)


def author_skill_bytes(source: bytes, stamped: bytes, proof, *, prepared_at=None) -> bytes:
    """Recover author bytes only when deterministic restamping proves the edit."""
    if proof is None or isinstance(proof, bool):
        return stamped
    try:
        if (not isinstance(proof, dict)
                or set(proof) != {'version', 'offset', 'length', 'original', 'author_sha256', 'timestamp_sha256'}
                or type(proof['version']) is not int or proof['version'] != 1):
            raise ValueError
        offset, length = proof['offset'], proof['length']
        if (type(offset) is not int or type(length) is not int or offset < 0 or length < 0
                or offset + length > len(stamped)):
            raise ValueError
        original = b64decode(proof['original'], validate=True)
        author = stamped[:offset] + original + stamped[offset + length:]
        if hashlib.sha256(author).hexdigest() != proof['author_sha256'] or not _owned(source):
            raise ValueError
        data, _ = parse_frontmatter(stamped.decode('utf-8'), required=True)
        timestamp = data['metadata']['updated_at']
        if not isinstance(timestamp, str) or not timestamp.endswith('Z'):
            raise ValueError
        instant = datetime.fromisoformat(timestamp[:-1] + '+00:00')
        if (_utc_text(instant) != timestamp or instant == _prior_timestamp(source)
                or (prepared_at is not None and timestamp != _revision_timestamp(source, prepared_at))
                or proof != _proof(author, stamped, timestamp) or _stamp_revision(author, timestamp) != stamped):
            raise ValueError
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        raise ValueError(_INVALID_PROOF) from None
    return author
