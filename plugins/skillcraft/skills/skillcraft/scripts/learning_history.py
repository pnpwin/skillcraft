"""Import selected native dialogues into the normal Learning reflection queue."""
import base64
from bisect import bisect_right
from hashlib import sha256
from heapq import merge
from html import unescape
import json
from pathlib import Path
import shlex
import sqlite3
from contextlib import closing, nullcontext
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl

from scripts import learning_history_patterns as patterns
from scripts.history_report import queue_receipts
from scripts.history_sources import (HistoryRejected, SOURCES, approved_source, archived_opencode_turns,
                                     read_sessions, require_allowed_turns, resolve_source)
from scripts.learning import CASE_TAG, SECRET, config_for, connection, prompt_key
from scripts.learning_after_turn import enqueue_observations, witness_key
from scripts.learning_automation import automation_approval
from scripts.learning_observations import TOPIC_TAG, topic_for, write_observation
from scripts.learning_reflection import (ReviewConflict, _holdout_cases,
                                         _lesson_review_only_historical_ids, historical_rule,
                                         historical_teaching_kind, holdout_identities)
from scripts.utils import safe_id
from scripts.yaml_dependency import yaml


_EXCERPT_LIMIT = 700
_PAIRED_EXCERPT_LIMIT = 4000
_MAX_REPEATED_TURNS = 12
_REPEATED_SOURCE_KIND = 'historical_repeated_source'
_REPEATED_REVIEW_SCHEMA = """
CREATE TABLE IF NOT EXISTS learning_repeated_history (
    id TEXT PRIMARY KEY,
    result TEXT NOT NULL
)
"""
_AWS_VALUE_OPTIONS = {
    '--endpoint-url', '--output', '--query', '--profile', '--region', '--color', '--ca-bundle',
    '--cli-read-timeout', '--cli-connect-timeout', '--cli-binary-format', '--cli-error-format',
    '--sso-session', '--services',
}
_MYSQL_COMMON_VALUE_FLAGS = 'PShu'
# Some clients reuse the same flag for a different purpose, such as dump -e.
_MYSQL_EXTRA_VALUE_FLAGS = {
    'mysql': 'De', 'mariadb': 'De', 'mysqlsh': 'De',
    'mysqladmin': 'ci', 'mariadb-admin': 'ci',
    'mysqlbinlog': 'dlor', 'mariadb-binlog': 'dlor',
    'mysqldump': 'rTw', 'mariadb-dump': 'rTw', 'mysqlpump': 'r',
}
_MYSQL_VALUE_OPTIONS = {
    '--database', '--execute', '--host', '--port', '--socket', '--user', '--protocol',
    '--defaults-file', '--defaults-extra-file', '--defaults-group-suffix', '--default-character-set',
    '--ssl-ca', '--ssl-capath', '--ssl-cert', '--ssl-key',
}
_SQLCMD_PASSWORD_OPTIONS = {'-P', '-z', '-Z'}
_SQLCMD_VALUE_OPTIONS = {
    '-a', '-c', '-d', '-f', '-F', '-h', '-H', '-i', '-J', '-K', '-l', '-m',
    '-o', '-q', '-Q', '-s', '-S', '-t', '-U', '-v', '-V', '-w', '-y', '-Y',
    '--authentication-method', '--driver-logging-level',
}
_REDIS_PASSWORD_OPTIONS = {'-a', '--pass', '--cluster-from-pass'}
_REDIS_ASKPASS_OPTIONS = {'--askpass', '--cluster-from-askpass'}
_REDIS_QUOTED_ESCAPES = {'n': '\n', 'r': '\r', 't': '\t', 'b': '\b', 'a': '\a'}
_REGISTRY_VALUE_OPTIONS = {
    '-c', '-H', '-l', '-u', '--config', '--context', '--host', '--log-level', '--tlscacert', '--tlscert', '--tlskey',
    '--username',
}
_PODMAN_VALUE_OPTIONS = {
    '--authfile', '--cdi-spec-dir', '--cert-dir', '--cgroup-manager', '--compat-auth-file', '--conmon',
    '--connection', '--events-backend', '--hooks-dir', '--identity', '--imagestore', '--module',
    '--network-cmd-path', '--network-config-dir', '--out', '--root', '--runroot', '--runtime', '--runtime-flag',
    '--secret', '--ssh', '--storage-driver', '--storage-opt', '--tls-ca', '--tls-cert', '--tls-details', '--tls-key',
    '--tmpdir', '--url', '--volumepath',
}
_REDIS_VALUE_OPTIONS = set((
    '-h -p -t -s -u -r -i -n -X -d -D --user --name --show-pushes --eval --rdb --functions-rdb '
    '--pipe-timeout --memkeys-samples --keystats-samples --cursor --top --pattern --count --quoted-pattern '
    '--lru-test --latency-percentiles --intrinsic-latency --sni --cacert --cacertdir --cert --key '
    '--tls-ciphers --tls-ciphersuites --cluster-from-user --cluster-replicas --cluster-timeout '
    '--cluster-pipeline --cluster-threshold --vset-recall --vset-recall-count --vset-recall-ef --vset-recall-ele'
).split())


def _is_serialized_credential_name(label):
    key = patterns.JSON_CODEPOINT.sub(lambda escape: chr(int(escape[1], 16)), label)
    key = patterns.SERIALIZED_KEY_SPACE.sub('_', key.strip())
    return patterns.SERIALIZED_CREDENTIAL_NAME.fullmatch(key) is not None


def _config_value_end(text, header):
    """Consume a credential scalar without dropping its sibling fields."""
    indent = patterns.CONFIG_PREFIX.match(header[0]).end()
    if 'explicit_indent' in header.re.groupindex and header['explicit_indent'] is not None:
        indent = len(header['explicit_indent'])
    value_end = header.end()
    for line in patterns.CONFIG_LINE.finditer(text, value_end):
        content = line[0]
        if content.strip():
            if len(content) - len(content.lstrip(' \t')) <= indent:
                if content.lstrip().startswith(('#', ';')):
                    continue
                break
            value_end = line.end()
    return value_end


def _redact_config_fields(text):
    parts = []
    end = 0
    for header in patterns.CONFIG_FIELD.finditer(text):
        if header.start() < end:
            continue
        if not _is_serialized_credential_name(_yaml_scalar_value(header['key'])):
            continue
        value = header['value'].strip()
        value_end = _config_value_end(text, header)
        # A quoted JSON value may start on the next line without extra indentation.
        if (not value or value.startswith('#')) and value_end == header.end():
            continue
        parts.extend((text[end:header.start()], '[redacted]\n'))
        end = value_end
    return ''.join(parts) + text[end:]


def _redact_multiline_quote(match):
    if '\n' in match[0] or '\r' in match[0]:
        return match['header'] + '[redacted]'
    return match[0]


def _redact_compact_credential(match):
    """Recognize JOSE headers and Discord snowflake identifiers without checking signatures."""
    header = match['header']
    segments = match[0].split('.')
    discord_shape = 5 <= len(segments[1]) <= 12 and 25 <= len(segments[2]) <= 128
    starts = [0]
    starts.extend(index + 1 for index, character in enumerate(header[:33]) if character == '_')
    for start in starts:
        candidate = header[start:]
        try:
            decoded = base64.urlsafe_b64decode(candidate + '=' * (-len(candidate) % 4))
            if discord_shape and 17 <= len(decoded) <= 20 and decoded.isdigit():
                suffix = '.' + '.'.join(segments[3:]) if len(segments) > 3 else ''
                return '[redacted]' + suffix
            value = json.loads(decoded)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict) and any(isinstance(value.get(key), str) for key in ('alg', 'enc')):
            return '[redacted]'
    return match[0]


def _redact_signed_query(match):
    raw = match[0]
    cluster = raw.rstrip(".!?*,;')")
    redacted = '[redacted]' + raw[len(cluster):]
    query = unescape(cluster).removeprefix('?')
    try:
        fields = [(name.casefold(), value) for name, value in parse_qsl(query, max_num_fields=128) if value]
    except ValueError:
        return redacted
    names = {name for name, _ in fields}
    if 'sig' in names and any(name == 'sv' and patterns.SAS_VERSION.match(value) for name, value in fields):
        return redacted
    if any({prefix + '-algorithm', prefix + '-signature'} <= names for prefix in ('x-amz', 'x-goog')):
        return redacted
    if 'signature' in names and names.intersection({'key-pair-id', 'ossaccesskeyid'}):
        return redacted
    return match[0]


def _structured_json_end(text, start, quote_width, limit):
    closes = {'{': '}', '[': ']'}
    stack = []
    in_string = False
    for token in patterns.JSON_STRUCTURE.finditer(text, start, limit):
        value = token[0]
        if value.endswith('"'):
            if len(value) % (2 * quote_width) == quote_width:
                in_string = not in_string
        elif not in_string:
            if value in closes:
                stack.append(closes[value])
            elif not stack or value != stack.pop():
                break
            elif not stack:
                if patterns.ESCAPED_JSON_VALUE_END.match(text, token.end(), limit):
                    return token.end()
                break
    return None


def _mapped_view(text, tokens, decode):
    """Keep offsets into the original spelling for edits selected on a decoded view."""
    parts = []
    offsets = []
    removed = [0]
    end = 0
    for token in tokens:
        value = decode(token)
        parts.extend((text[end:token.start()], value))
        removed.append(removed[-1] + len(token[0]) - len(value))
        offsets.append(token.end() - removed[-1])
        end = token.end()

    def original_offset(position):
        return position + removed[bisect_right(offsets, position)]

    return ''.join(parts) + text[end:], original_offset


def _json_quote_view(text):
    def quote(token):
        slash_count = len(token['escapes'])
        # A wrapper doubles each slash and adds a slash to literal quotes. The
        # odd factor counts the Unicode introducer plus preceding encoded slashes.
        wrapper_width = slash_count & -slash_count
        return '\\' * (slash_count + wrapper_width - 1) + '"'

    return _mapped_view(text, patterns.JSON_UNICODE_QUOTE.finditer(text), quote)


def _json_string_view(text):
    # Work on strings, including an incomplete last string. Parsing and
    # re-serializing objects would discard duplicate keys and adjacent prose.
    escapes = (token for string in patterns.JSON_STRING.finditer(text)
               for token in patterns.JSON_ESCAPE.finditer(text, string.start(1), string.end(1)))
    return _mapped_view(text, escapes, lambda token: json.loads('"' + token[0] + '"'))


def _spellings(text):
    yield text
    if '\\' in text and '"' in text:
        decoded, _ = _json_string_view(text)
        if decoded != text:
            yield decoded


def _redact_private_values(text):
    if '\\' in text and '"' in text:
        decoded, offset = _json_string_view(text)
        edits = [(offset(match.start()), offset(match.end()), '[redacted]')
                 for match in patterns.PRIVATE_VALUE.finditer(decoded)]
        if edits:
            text = _apply_redactions(text, edits)
    return patterns.PRIVATE_VALUE.sub('[redacted]', text)


def _yaml_scalar_ranges(text):
    """Find explicit YAML scalars that can contain embedded JSON."""
    end = 0
    for header in patterns.YAML_SCALAR_HEADER.finditer(text):
        if header.start() < end:
            continue
        start = header.start('value')
        value_end = _config_value_end(text, header)
        if header['value'].startswith("'"):
            quoted = patterns.YAML_SINGLE_QUOTED_VALUE.match(text, start, value_end)
            if not quoted:
                continue
            end = quoted.end()
        elif patterns.YAML_BLOCK_VALUE.fullmatch(header['value']):
            end = value_end
        else:
            continue
        yield start, end


def _yaml_flow_collection_end(text, start, limit):
    pairs = {
        yaml.tokens.FlowSequenceStartToken: yaml.tokens.FlowSequenceEndToken,
        yaml.tokens.FlowMappingStartToken: yaml.tokens.FlowMappingEndToken,
    }
    closes = set(pairs.values())
    stack = []
    try:
        for token in yaml.scan(text[start:limit], Loader=yaml.SafeLoader):
            kind = type(token)
            if kind in pairs:
                stack.append(pairs[kind])
            elif kind in closes:
                if not stack or kind != stack.pop():
                    break
                if not stack:
                    end = start + token.end_mark.index
                    if patterns.YAML_FLOW_COLLECTION_END.match(text, end, limit):
                        return end
                    break
    except yaml.YAMLError:
        pass
    try:
        # JSON permits tab whitespace in a collection. The YAML scanner can
        # reject it even when the JSON value is complete.
        _, end = json.JSONDecoder().raw_decode(text[start:limit])
    except (ValueError, RecursionError):
        return limit
    if patterns.YAML_FLOW_COLLECTION_END.match(text, start + end, limit):
        return start + end
    return limit


def _yaml_flow_scalar_end(text, start, limit):
    # The synthetic '[' gives the scanner the same delimiter rules as the
    # surrounding flow collection. Stop after the first value token.
    try:
        for token in yaml.scan('[' + text[start:limit], Loader=yaml.SafeLoader):
            if isinstance(token, yaml.tokens.ScalarToken):
                end = start + token.end_mark.index - 1
                if patterns.YAML_FLOW_SCALAR_END.match(text, end, limit):
                    return end
                break
            if not isinstance(token, (yaml.tokens.StreamStartToken, yaml.tokens.FlowSequenceStartToken)):
                break
    except yaml.YAMLError:
        pass
    return None


def _yaml_has_open_flow(text, start, position):
    closes = {'{': '}', '[': ']'}
    stack = []
    for token in patterns.YAML_FLOW_STRUCTURE.finditer(text, start, position):
        bracket = token['bracket']
        if bracket in closes:
            stack.append(closes[bracket])
        elif bracket:
            if stack and stack[-1] == bracket:
                stack.pop()
            else:
                stack.clear()
    return bool(stack)


def _toml_collection_end(text, start, limit):
    closes = {'{': '}', '[': ']'}
    stack = []
    for token in patterns.TOML_STRUCTURE.finditer(text, start, limit):
        bracket = token['bracket']
        if bracket in closes:
            stack.append(closes[bracket])
        elif bracket:
            if not stack or bracket != stack.pop():
                break
            if not stack:
                if patterns.TOML_VALUE_END.match(text, token.end(), limit):
                    return token.end()
                break
    return None


def _is_toml_credential_path(key):
    return any(
        _is_serialized_credential_name(_yaml_scalar_value(part[0]))
        for part in patterns.TOML_KEY_PART.finditer(key)
    )


def _redact_toml_credentials(text):
    if not patterns.TOML_FIELD.search(text):
        return text
    blocks = iter(_yaml_scalar_ranges(text))
    block = next(blocks, None)
    tokens = (token for token in patterns.TOML_STRUCTURE.finditer(text) if not token['bracket'])
    token = next(tokens, None)
    edits = []
    sensitive_sections = {}
    end = 0
    collection_end = 0
    entries = merge(patterns.TOML_FIELD.finditer(text), patterns.TOML_SECTION.finditer(text), key=lambda entry: entry.start())
    for field in entries:
        begin = field.start()
        if begin < end:
            continue
        while block and block[1] <= begin:
            block = next(blocks, None)
        scope_start, limit = block if block and block[0] <= begin else (0, len(text))
        while token and token.end() <= begin:
            token = next(tokens, None)
        if token and token.start() < begin:
            quote_width = 0
            if token['string']:
                marker = token[0][0]
                quote_width = 3 if token[0].startswith(marker * 3) else 1
                if not token[0].endswith(marker * quote_width):
                    quote_width = 0
            scope_start = max(scope_start, token.start() + quote_width)
            limit = min(limit, token.end() - quote_width)
        scope = scope_start, limit
        if field.re is patterns.TOML_SECTION:
            if field['key'] and begin < collection_end:
                continue
            sensitive_sections[scope] = bool(field['key']) and _is_toml_credential_path(field['key'])
            continue
        begin, start = field.start('key'), field.end()
        if start >= limit:
            continue
        sensitive = sensitive_sections.get(scope) or _is_toml_credential_path(field['key'])
        if text[start] in '[{':
            if not sensitive and begin < collection_end:
                continue
            stop = _toml_collection_end(text, start, limit)
            if stop is not None:
                collection_end = max(collection_end, stop)
            if not sensitive:
                continue
            end = stop if stop is not None else limit
        elif not sensitive:
            continue
        else:
            value = patterns.TOML_STRING.match(text, start, limit) or patterns.TOML_BARE_VALUE.match(text, start, limit)
            if value is None or not patterns.TOML_VALUE_END.match(text, value.end(), limit):
                continue
            end = value.end()
        if end == limit:
            while end > start and text[end - 1] in '\r\n':
                end -= 1
        edits.append((begin, end, '[redacted]'))
    return _apply_redactions(text, edits)


def _yaml_scalar_value(label):
    if not label.startswith(("'", '"')):
        return label
    try:
        for token in yaml.scan(label, Loader=yaml.SafeLoader):
            if isinstance(token, yaml.tokens.ScalarToken):
                return token.value
    except yaml.YAMLError:
        pass
    return label.strip("'\"")


def _yaml_anchor_documents(text):
    """Find YAML documents in a dialogue without constructing tagged objects."""
    ranges = []
    end = 0
    for fence in patterns.YAML_FENCE.finditer(text):
        ranges.extend(((end, fence.start()), fence.span('body')))
        end = fence.end()
    ranges.append((end, len(text)))
    ranges.extend(
        (header.end(), _config_value_end(text, header))
        for header in patterns.YAML_SCALAR_HEADER.finditer(text)
        if patterns.YAML_BLOCK_VALUE.fullmatch(header['value'])
    )
    ranges.reverse()
    while ranges:
        start, limit = ranges.pop()
        if not (patterns.YAML_ANCHOR.search(text, start, limit) and patterns.YAML_ALIAS.search(text, start, limit)):
            continue
        try:
            roots = list(yaml.compose_all(text[start:limit], Loader=yaml.SafeLoader))
        except RecursionError:
            continue
        except yaml.YAMLError as error:
            for mark in (getattr(error, 'problem_mark', None), getattr(error, 'context_mark', None)):
                if mark is None:
                    continue
                stop = start + mark.index
                line_start = max(text.rfind('\n', start, stop), text.rfind('\r', start, stop)) + 1
                if (start < line_start < limit and patterns.YAML_ANCHOR.search(text, start, line_start)
                        and patterns.YAML_ALIAS.search(text, start, line_start)):
                    ranges.extend(((line_start, limit), (start, line_start)))
                    break
            else:
                anchor = patterns.YAML_ANCHOR_LINE.search(text, start, limit)
                if anchor and anchor.start() > start:
                    ranges.append((anchor.start(), limit))
        else:
            for root in roots:
                yield start, root


def _yaml_sensitive_alias_edits(text, start, stop, sensitive_spans):
    sensitive_anchors = set()
    try:
        for token in yaml.scan(text[start:stop], Loader=yaml.SafeLoader):
            position = start + token.start_mark.index
            if isinstance(token, yaml.tokens.AnchorToken):
                if any(begin <= position < end for begin, end, _ in sensitive_spans):
                    sensitive_anchors.add(token.value)
            elif isinstance(token, yaml.tokens.AliasToken) and token.value in sensitive_anchors:
                yield position, start + token.end_mark.index, '"[redacted]"'
    except yaml.YAMLError:
        return


def _has_yaml_anchor_links(text):
    return (
        (patterns.YAML_ANCHOR.search(text) or patterns.YAML_ESCAPED_ANCHOR.search(text))
        and (patterns.YAML_ALIAS.search(text) or patterns.YAML_ESCAPED_ALIAS.search(text))
    )


def _redact_yaml_anchor_graph(text):
    if not _has_yaml_anchor_links(text):
        return text
    quoted_edits = []
    for token in patterns.YAML_FLOW_VALUE_RANGE.finditer(text):
        source = token['quoted']
        if not source or not _has_yaml_anchor_links(source):
            continue
        decoded = _yaml_scalar_value(source)
        try:
            redacted = _redact_yaml_anchor_graph(decoded)
        except RecursionError:
            redacted = '[redacted]'
        if redacted != decoded:
            # Use full Unicode code points. JSON surrogate pairs are not valid
            # supplementary characters for consumers that parse this as YAML.
            encoded = json.dumps(redacted, ensure_ascii=False)
            encoded = patterns.YAML_JSON_CONTROL.sub(lambda control: f'\\u{ord(control[0]):04x}', encoded)
            quoted_edits.append((*token.span('quoted'), encoded))
    text = _apply_redactions(text, quoted_edits)
    edits = []
    for offset, root in _yaml_anchor_documents(text):
        if root is None:
            continue
        sensitive_spans = []
        pending = [(root, False)]
        visited = set()
        while pending:
            node, sensitive = pending.pop()
            state = (id(node), sensitive)
            if state in visited:
                continue
            visited.add(state)
            if sensitive:
                start = offset + node.start_mark.index
                end = offset + node.end_mark.index
                while end > start and text[end - 1] in ' \t\r\n':
                    end -= 1
                if start < end:
                    sensitive_spans.append((start, end, '"[redacted]"'))
            if isinstance(node, yaml.nodes.MappingNode):
                for key, value in node.value:
                    secret_key = isinstance(key, yaml.nodes.ScalarNode) and _is_serialized_credential_name(key.value)
                    # A neutral key and quoted value keep the mapping readable
                    # and prevent later text scrubbers from reinterpreting it.
                    pending.extend(((key, sensitive or secret_key), (value, sensitive or secret_key)))
            elif isinstance(node, yaml.nodes.SequenceNode):
                pending.extend((child, sensitive) for child in node.value)
        if sensitive_spans:
            edits.extend(sensitive_spans)
            edits.extend(_yaml_sensitive_alias_edits(
                text, offset + root.start_mark.index, offset + root.end_mark.index, sensitive_spans,
            ))
    return _apply_redactions(text, edits)


def _redact_yaml_flow_credentials(text):
    edits = []
    scope_ranges = iter(_yaml_scalar_ranges(text))
    scope = next(scope_ranges, None)
    inline_ranges = (
        (token.start('quoted') + 1, token.end('quoted') - 1) if token['quoted'] else token.span('comment')
        for token in patterns.YAML_FLOW_VALUE_RANGE.finditer(text)
    )
    inline = next(inline_ranges, None)
    end = 0
    for field in patterns.YAML_FLOW_FIELD.finditer(text):
        begin = field.start('key')
        if begin < end or not _is_serialized_credential_name(_yaml_scalar_value(field['key'])):
            continue
        while scope and scope[1] <= begin:
            scope = next(scope_ranges, None)
        scope_start, limit = scope if scope and scope[0] <= begin else (0, len(text))
        while inline and inline[1] <= begin:
            inline = next(inline_ranges, None)
        if inline and inline[0] <= begin:
            scope_start = max(scope_start, inline[0])
            limit = min(limit, inline[1])
        if field['collection'] is None:
            stop = _yaml_flow_scalar_end(text, field.end(), limit)
            if stop is None:
                # Ambiguous scalars can be line-oriented configuration or
                # malformed JSON, which have different recovery boundaries.
                if field['key'].startswith(("'", '"')) or not _yaml_has_open_flow(text, scope_start, begin):
                    continue
                stop = limit
            end = stop
        else:
            end = _yaml_flow_collection_end(text, field.start('collection'), limit)
        if end == limit:
            while end > begin and text[end - 1] in '\r\n':
                end -= 1
        edits.append((begin, end, '[redacted]'))
    return _apply_redactions(text, edits)


def _json_object_boundaries(text, yaml_ranges):
    """Track outer object ranges, including an object truncated at the end."""
    starts = []
    ends = []
    depth = 0
    in_string = False
    scalar_end = None
    yaml_values = iter(yaml_ranges)
    yaml_value = next(yaml_values, None)
    for token in patterns.JSON_STRUCTURE.finditer(text):
        value = token[0]
        position = token.start()
        if depth and scalar_end is not None and position >= scalar_end:
            ends.append(scalar_end)
            depth = 0
        if depth == 0:
            if value == '{' and patterns.JSON_OBJECT_HEAD.match(text, position):
                while yaml_value and yaml_value[1] <= position:
                    yaml_value = next(yaml_values, None)
                scalar_end = yaml_value[1] if yaml_value and yaml_value[0] < position else None
                starts.append(position)
                depth = 1
                in_string = False
        elif value.endswith('"'):
            if len(value) % 2:
                in_string = not in_string
        elif not in_string:
            if value == '{':
                depth += 1
            elif value == '}':
                depth -= 1
                if depth == 0:
                    ends.append(token.end())
    if depth and scalar_end is not None:
        ends.append(scalar_end)
    return starts, ends


def _redact_json_credentials(raw):
    text, original_offset = _json_quote_view(raw)
    yaml_ranges = list(_yaml_scalar_ranges(text))
    yaml_values = iter(yaml_ranges)
    yaml_value = next(yaml_values, None)
    edits = []
    end = 0
    object_boundaries = None
    config_fields = None
    for field in patterns.JSON_FIELD.finditer(text):
        if field.start() < end:
            continue
        if not _is_serialized_credential_name(field['key']):
            continue
        position = field.start()
        while yaml_value and yaml_value[1] <= position:
            yaml_value = next(yaml_values, None)
        inside_yaml_value = yaml_value is not None and yaml_value[0] <= position
        limit = yaml_value[1] if inside_yaml_value else len(text)
        start = field.end()
        delimiter = field['escapes'] + '"'
        structured = text[start:start + 1] in {'[', '{'}
        quoted_value = text.startswith(delimiter, start)
        close = None
        if structured:
            value_end = _structured_json_end(text, start, len(delimiter), limit)
        elif quoted_value:
            # At this encoding depth each original slash expands to one
            # delimiter width. An odd multiple closes the value.
            width = len(delimiter)
            close = next((quote for quote in patterns.JSON_QUOTE.finditer(text, start + width, limit)
                          if len(quote[0]) % (2 * width) == width), None)
            value_end = (close.end() if close and patterns.ESCAPED_JSON_VALUE_END.match(text, close.end(), limit)
                         else None)
        else:
            primitive = patterns.JSON_PRIMITIVE.match(text, start, limit)
            value_end = (primitive.end() if primitive and patterns.ESCAPED_JSON_VALUE_END.match(text, primitive.end(), limit)
                         else None)
        if value_end is None:
            value_end = limit
            if inside_yaml_value:
                while value_end > start and text[value_end - 1] in '\r\n':
                    value_end -= 1
            elif not structured and not field['escapes']:
                # Let the configuration parser handle a line-oriented field.
                if object_boundaries is None:
                    object_boundaries = _json_object_boundaries(text, yaml_ranges)
                starts, ends = object_boundaries
                if bisect_right(starts, position) == bisect_right(ends, position):
                    if config_fields is None:
                        config_fields = {match.start('key'): match for match in patterns.CONFIG_FIELD.finditer(text)}
                    config = config_fields.get(position)
                    if config:
                        if not quoted_value or (
                            close and close.end() <= _config_value_end(text, config)
                            and patterns.YAML_QUOTED_VALUE_END.match(text, close.end())
                        ):
                            continue
        edits.append((original_offset(position), original_offset(value_end), '[redacted]'))
        end = value_end
    return _apply_redactions(raw, edits)


def _shell_secret_end(text, start, end):
    # Expansions can contain quoted secrets and extend past the matched word.
    if (patterns.SHELL_EXPANSION.search(text, start, end) or patterns.SHELL_EXPANSION.match(text, end)
            or patterns.SHELL_EXPANSION.match(text, end - 1)):
        return len(text)
    return end


def _shell_word_text(raw):
    try:
        return next(iter(shlex.split(raw)), '')
    except ValueError:
        return raw.lstrip("\"'")


def _skip_shell_redirects(text, offset, *, redirects=None):
    while redirect := patterns.SHELL_REDIRECT.match(text, offset):
        target = patterns.SHELL_ARGUMENT.match(text, redirect.end())
        if target is None or _shell_secret_end(text, *target.span('word')) != target.end():
            return offset, False
        if redirects is not None:
            redirects.append((redirect['operator'], target))
        offset = target.end()
    return offset, True


def _sshpass_option_edits(text, offset):
    """Yield edits for sshpass options before its child command."""
    while argument := patterns.SHELL_ARGUMENT.match(text, offset):
        begin, offset = argument.span('word')
        option = _shell_word_text(argument['word'])
        if not option.startswith('-') or option == '--':
            return
        flags = option[1:].lstrip('v')
        if not flags or flags[0] in 'heV':
            continue
        flag = flags[0]
        if flag not in 'Pdfp':
            return
        value_start = begin
        if len(flags) == 1:
            value = patterns.SHELL_ARGUMENT.match(text, offset)
            if value is None:
                # The tokenizer cannot resolve a missing or opaque argument.
                yield begin, len(text), f'-{flag} [redacted]'
                return
            value_start, offset = value.span('word')
        secret_end = _shell_secret_end(text, value_start, offset)
        if secret_end != offset:
            yield begin, secret_end, f'-{flag} [redacted]'
            return
        if flag in 'pP':
            # Keep the child command and its flags. Mask custom prompts too
            # so a prompt such as Password: cannot consume the rest of the line.
            replacement = '[redacted]' if flag == 'p' else '[prompt]'
            verbosity = option[1:len(option) - len(flags)]
            yield begin, offset, f'-{verbosity}{flag} {replacement}'


def _aws_opaque_argument_edits(text, offset, *, configuring):
    # Once argument boundaries become uncertain, either a literal credential
    # name or a configuration command can indicate a later sensitive value.
    if not configuring:
        hint = patterns.AWS_CONFIGURATION_HINT.search(text, offset)
        if hint is None:
            return
        offset = hint.end()
    yield offset, len(text), ' [redacted]'


def _aws_configure_edits(text, offset):
    """Redact the value of a sensitive aws configure set key."""
    subcommand = ('configure', 'set')
    position = 0
    options = True
    while argument := patterns.SHELL_ARGUMENT.match(text, offset):
        begin, offset = argument.span('word')
        word = _shell_word_text(argument['word'])
        is_option = options and word.startswith('--')
        if _shell_secret_end(text, begin, offset) != offset:
            yield from _aws_opaque_argument_edits(text, begin, configuring=position > 0)
            return
        if is_option:
            if word == '--':
                options = False
            elif word in _AWS_VALUE_OPTIONS:
                value = patterns.SHELL_ARGUMENT.match(text, offset)
                if value is None or _shell_secret_end(text, *value.span('word')) != value.end():
                    yield from _aws_opaque_argument_edits(text, offset, configuring=position > 0)
                    return
                offset = value.end()
            continue
        if position < len(subcommand):
            if word != subcommand[position]:
                return
        elif position == len(subcommand):
            if not (patterns.CREDENTIAL_NAME.fullmatch(word.rsplit('.', 1)[-1]) or patterns.SHELL_VARIABLE.search(word)):
                return
        else:
            yield begin, offset, '[redacted]'
            return
        position += 1
    remaining = text[offset:].lstrip(' \t')
    if offset < len(text) and (position > len(subcommand)
                               or (position == len(subcommand) and patterns.SHELL_EXPANSION.match(remaining))):
        yield offset, len(text), ' [redacted]'
    elif patterns.SHELL_EXPANSION.match(remaining):
        yield from _aws_opaque_argument_edits(text, offset, configuring=position > 0)


def _mysql_opaque_argument_edits(text, offset, value_flags):
    for option in patterns.MYSQL_PASSWORD_HINT.finditer(text, offset):
        flag = option['flag']
        if flag.startswith('--') or not set(flag[1:-1]).intersection(value_flags):
            yield option.start(), len(text), flag + '[redacted]'
            return


def _mysql_option(word, value_flags):
    """Find the first short option in the bundle that takes an argument."""
    if word.startswith('--'):
        password = patterns.MYSQL_LONG_PASSWORD.match(word)
        return (password[0] if password else ''), word in _MYSQL_VALUE_OPTIONS
    if word.startswith('-'):
        for index, flag in enumerate(word[1:], 2):
            if flag == 'p':
                return word[:index], False
            if flag in value_flags:
                return '', index == len(word)
            if not (flag.isascii() and flag.isalpha()):
                break
    return '', False


def _mysql_password_edits(text, offset, executable):
    """Redact attached passwords, keeping a standalone -p prompt."""
    value_flags = _MYSQL_COMMON_VALUE_FLAGS + _MYSQL_EXTRA_VALUE_FLAGS.get(executable, '')
    while True:
        offset, resolved = _skip_shell_redirects(text, offset)
        argument = patterns.SHELL_ARGUMENT.match(text, offset)
        if argument is None or not resolved:
            break
        begin, offset = argument.span('word')
        word = _shell_word_text(argument['word'])
        if word == '--':
            return
        password, needs_value = _mysql_option(word, value_flags)
        end = _shell_secret_end(text, begin, offset)
        if password and (len(password) < len(word) or end != offset):
            yield begin, end, password + '[redacted]'
            offset = end
        elif end != offset:
            yield from _mysql_opaque_argument_edits(text, begin, value_flags)
            return
        elif needs_value:
            value = patterns.SHELL_ARGUMENT.match(text, offset)
            if value is None or _shell_secret_end(text, *value.span('word')) != value.end():
                yield from _mysql_opaque_argument_edits(text, offset, value_flags)
                return
            # Keep checking option-shaped arguments when clients disagree on flag arity.
            if not _shell_word_text(value['word']).startswith('-'):
                offset = value.end()
    if not resolved or patterns.SHELL_EXPANSION.match(text[offset:].lstrip(' \t')):
        yield from _mysql_opaque_argument_edits(text, offset, value_flags)


def _shell_command_arguments(text, offset, redirects):
    arguments = []
    while True:
        offset, resolved = _skip_shell_redirects(text, offset, redirects=redirects)
        argument = patterns.SHELL_ARGUMENT.match(text, offset)
        if not resolved or patterns.SHELL_EXPANSION.match(text[offset:].lstrip(' \t')):
            return arguments, offset
        if argument is None or argument['word'].startswith('#'):
            return arguments, None
        start, offset = argument.span('word')
        if _shell_secret_end(text, start, offset) != offset:
            return arguments, start
        arguments.append((_shell_word_text(argument['word']), start, offset))


def _shell_prefix_redirects(text, offset, end):
    segment_start = offset
    redirects = []
    while offset < end:
        if redirect := patterns.SHELL_REDIRECT.match(text, offset, end):
            redirects.append(redirect)
            offset = redirect.end()
        elif operator := patterns.SHELL_LIST_OPERATOR.match(text, offset, end):
            offset = operator.end()
            if operator[0].strip() not in {'|', '|&'}:
                segment_start = offset
        elif argument := patterns.SHELL_ARGUMENT.match(text, offset, end):
            if argument['word'].startswith('#'):
                newline = text.find('\n', argument.start('word'), end)
                offset = newline + 1 if newline != -1 else end
            else:
                offset = argument.end()
        else:
            offset += 1
    return segment_start, redirects


def _shell_input_prefix(text, command_start):
    line_start = max(text.rfind('\n', 0, command_start), text.rfind('\r', 0, command_start)) + 1
    while continuation := patterns.SHELL_PIPE_CONTINUATION.search(text[:line_start]):
        pipe = continuation.start()
        line_start = max(text.rfind('\n', 0, pipe), text.rfind('\r', 0, pipe)) + 1
    return _shell_prefix_redirects(text, line_start, command_start)


def _shell_stdin_edits(text, command_start, redirects):
    # A pipeline or here-string can store the password outside the Redis arguments.
    line_start, prefix = _shell_input_prefix(text, command_start)
    if '|' in text[line_start:command_start]:
        yield line_start, command_start, '[redacted] | '
    prefix_redirects = []
    for redirect in prefix:
        if redirect.start() < line_start:
            continue
        operator = redirect['operator']
        following = text[redirect.end():command_start].lstrip(' \t')
        if operator in {'<', '<<<'} and patterns.SHELL_EXPANSION.match(following):
            yield redirect.end(), command_start, ' [redacted] '
        elif operator == '<<<':
            target = patterns.SHELL_ARGUMENT.match(text, redirect.end(), command_start)
            if target is not None:
                prefix_redirects.append((operator, target))
    for operator, target in prefix_redirects + redirects:
        if operator == '<<<':
            start, end = target.span('word')
            limit = command_start if start < command_start else len(text)
            yield start, min(limit, _shell_secret_end(text, start, end)), '[redacted]'


def _redis_keyword(word, quoted_input):
    # Redis can interpret another layer of quotes after the shell splits argv.
    if quoted_input:
        def decode_quoted(quote):
            decoded = patterns.REDIS_KEYWORD_ESCAPE.sub(
                lambda match: chr(int(match[1], 16)) if match[1] else _REDIS_QUOTED_ESCAPES.get(match[2], match[2]),
                quote[1],
            )
            return shlex.quote(decoded)

        word = _shell_word_text(patterns.REDIS_DOUBLE_QUOTED.sub(decode_quoted, word))
    return word.casefold()


def _redis_hello_passwords(arguments, quoted_input):
    position = 1  # The first argument to HELLO is its protocol version.
    while position < len(arguments):
        option = _redis_keyword(arguments[position][0], quoted_input)
        if option == 'auth' and position + 2 < len(arguments):
            yield arguments[position + 2]
            position += 3
        elif option == 'setname' and position + 1 < len(arguments):
            position += 2
        else:
            return


def _redis_cli_edits(text, command, *, collect_heredocs=None):
    redirects = []
    arguments, opaque = _shell_command_arguments(text, command.end(), redirects)
    if opaque is not None:
        yield opaque, len(text), ' [redacted]'
    value_for = ''
    cluster = False
    reads_stdin = False
    reads_password = False
    quoted_input = False
    name = None
    for index, (word, start, end) in enumerate(arguments):
        if value_for in _REDIS_PASSWORD_OPTIONS:
            yield start, end, '[redacted]'
        if value_for:
            value_for = ''
            continue
        flag, separator, _ = word.partition('=')
        if flag in _REDIS_PASSWORD_OPTIONS:
            if separator:
                yield start, end, flag + '=[redacted]'
            else:
                value_for = flag
        elif word in {'-x', '-X'}:
            reads_stdin = True
            if word == '-X':
                value_for = word
        elif word in _REDIS_ASKPASS_OPTIONS:
            reads_password = True
        elif word == '--quoted-input':
            quoted_input = True
        elif word in _REDIS_VALUE_OPTIONS:
            value_for = word
        elif word == '--cluster':
            cluster = True
        elif not cluster and not word.startswith('-'):
            name = _redis_keyword(word, quoted_input)
            operands = arguments[index + 1:]
            if name == 'auth' and operands:
                # The password is the first argument with no username and the second otherwise.
                _, begin, stop = operands[min(len(operands), 2) - 1]
                yield begin, stop, '[redacted]'
            elif name == 'hello':
                for _, begin, stop in _redis_hello_passwords(operands, quoted_input):
                    yield begin, stop, '[redacted]'
            reads_password = reads_password or (reads_stdin and name in {'auth', 'hello'})
            break
    if collect_heredocs is not None:
        if reads_password or (name is None and not cluster and not reads_stdin):
            collect_heredocs(command.start(), redirects, reads_password)
    elif reads_password:
        yield from _shell_stdin_edits(text, command.start(), redirects)


def _shell_command_without_expansions(text, offset):
    # Keep offsets stable so callers can redact and resolve redirects on the original text.
    closers = []
    edits = []
    end = len(text)
    for token in patterns.SHELL_COMMAND_TOKEN.finditer(text, offset):
        value = token[0]
        if value in {'(', '${'}:
            if not closers:
                begin = token.start()
                if value == '(' and begin > offset and text[begin - 1] in '$<>':
                    begin -= 1
            closers.append(')' if value == '(' else '}')
        elif closers:
            if value == closers[-1]:
                closers.pop()
                if not closers:
                    edits.append((begin, token.end(), 'x' * (token.end() - begin)))
        elif value in {'\n', '\r', '|', '&', ';', ')'}:
            end = token.start()
            break
        elif value.startswith('`'):
            edits.append((*token.span(), 'x' * len(value)))
        elif value.startswith('"') and (expansion := patterns.SHELL_EXPANSION.search(value)):
            start = token.start() + expansion.start()
            stop = token.end() - int(value.endswith('"'))
            edits.append((start, stop, 'x' * (stop - start)))
    if closers:
        edits.append((begin, end, 'x' * (end - begin)))
    return _apply_redactions(text[:end], edits)


def _sqlcmd_arguments(text, offset):
    # Windows transcripts can use CMD or PowerShell continuations.
    command, to_raw = _fold_with_offsets(text[offset:], patterns.SQLCMD_CONTINUATION, 'continuation')
    command = patterns.SQLCMD_SHELL_ESCAPE.sub(lambda escape: '\\' + escape['character'], command)
    arguments, opaque = _shell_command_arguments(command, 0, [])
    if opaque is not None:
        view = _shell_command_without_expansions(command, 0)
        arguments, _ = _shell_command_arguments(view, 0, [])
    for word, start, end in arguments:
        start, end = offset + to_raw(start), offset + to_raw(end)
        if word == '--%' and text[start:start + 3] == '--%':
            # PowerShell passes this part literally up to a pipeline or a newline.
            end = start + 3
            while argument := patterns.SQLCMD_LITERAL_ARGUMENT.match(text, end):
                begin, end = argument.span('word')
                yield _shell_word_text(argument['word']), begin, end
            return
        yield word, start, end


def _sqlcmd_password_edits(text, offset):
    value_for = ''
    for word, start, end in _sqlcmd_arguments(text, offset):
        if value_for in _SQLCMD_PASSWORD_OPTIONS:
            yield start, end, '[redacted]'
        if value_for:
            value_for = ''
            continue
        if word == '--':
            return
        flag = word[:2]
        if flag in _SQLCMD_PASSWORD_OPTIONS:
            if len(word) == 2:
                value_for = flag
            else:
                separator = '=' if word[2] == '=' else ''
                yield start, end, flag + separator + '[redacted]'
        elif word in _SQLCMD_VALUE_OPTIONS:
            value_for = word


def _registry_login_edits(text, command, *, collect_heredocs=None):
    podman = command['registry'].startswith('podman')
    value_options = _REGISTRY_VALUE_OPTIONS | _PODMAN_VALUE_OPTIONS if podman else _REGISTRY_VALUE_OPTIONS
    redirects = []
    arguments, opaque = _shell_command_arguments(text, command.end(), redirects)
    if opaque is not None:
        view = _shell_command_without_expansions(text, command.end())
        redirects.clear()
        arguments, _ = _shell_command_arguments(view, command.end(), redirects)
    value_for = ''
    login = False
    reads_password = False
    podman_prompts = podman
    for word, start, end in arguments:
        if value_for:
            if value_for == 'password':
                if word == '-':
                    reads_password = True
                else:
                    yield start, end, '[redacted]'
            value_for = ''
            continue
        if word == '--':
            break
        flag, separator, value = word.partition('=')
        if word.startswith('-') and not word.startswith('--'):
            short = word[1:].lstrip('Dhrv' if podman else 'Dh')
            if short and short[0] in 'cHlup':
                flag = '-' + short[0]
                value = short[1:].removeprefix('=')
                separator = '=' if len(short) > 1 else ''
        if login and flag in {'-p', '--password'}:
            podman_prompts = False
            if not separator:
                value_for = 'password'
            elif value == '-':
                reads_password = True
            else:
                yield start, end, flag + '=[redacted]'
        elif login and flag == '--password-stdin':
            reads_password = reads_password or not separator or value.casefold() in {'1', 't', 'true'}
        elif flag in value_options:
            if not separator:
                value_for = 'option'
            if login and flag == '--secret':
                podman_prompts = False
        elif login and flag == '--get-login' and (not separator or value.casefold() in {'1', 't', 'true'}):
            podman_prompts = False
        elif not login and not word.startswith('-'):
            computed_login = (opaque is not None and text[start:end] != view[start:end]
                              and patterns.REGISTRY_COMPUTED_LOGIN.search(text, start, end))
            if word != 'login' and not computed_login:
                return
            login = True
    if opaque is not None and login:
        yield opaque, len(view), ' [redacted]'
        # A shell expansion can supply the stdin flag or the password operand.
        reads_password = True
    if reads_password or (login and podman_prompts):
        if collect_heredocs is not None:
            collect_heredocs(command.start(), redirects, True)
        else:
            yield from _shell_stdin_edits(text, command.start(), redirects)


def _apply_redactions(text, edits):
    parts = []
    end = 0
    for start, stop, replacement in sorted(edits):
        if start >= end:
            parts.extend((text[end:start], replacement))
        end = max(end, stop)
    return ''.join(parts) + text[end:]


def _redis_interactive_edits(text):
    for line in patterns.REDIS_INPUT_LINE.finditer(text):
        command = patterns.REDIS_INPUT_ARGUMENT.match(text, line.start(), line.end())
        if command is not None:
            word = _redis_keyword(command['word'], quoted_input=True).partition('\x00')[0]
            if patterns.REDIS_REPEAT.fullmatch(word):
                command = patterns.REDIS_INPUT_ARGUMENT.match(text, command.end(), line.end())
        if command is None:
            continue
        name = _redis_keyword(command['word'], quoted_input=True)
        if name == 'hello':
            operands = []
            offset = command.end()
            while argument := patterns.REDIS_INPUT_ARGUMENT.match(text, offset, line.end()):
                operands.append((argument['word'], *argument.span('word')))
                offset = argument.end()
            for _, begin, stop in _redis_hello_passwords(operands, quoted_input=True):
                yield begin, stop, '[redacted]'
        elif name == 'auth' and text[command.end():line.end()].strip():
            yield command.end(), line.end(), ' [redacted]'


def _fold_with_offsets(text, pattern, group=0):
    parts = []
    folded_starts = []
    removed = [0]
    end = 0
    for continuation in pattern.finditer(text):
        begin, stop = continuation.span(group)
        parts.append(text[end:begin])
        folded_starts.append(begin - removed[-1])
        removed.append(removed[-1] + stop - begin)
        end = stop

    def to_raw(offset):
        return offset + removed[bisect_right(folded_starts, offset)]

    return ''.join(parts) + text[end:], to_raw


def _redact_shell_heredocs(raw):
    if '<' not in raw:
        return raw
    # Collect header offsets on folded shell syntax. Quoted bodies retain physical lines.
    folded, to_raw = _fold_with_offsets(raw, patterns.SHELL_CONTINUATION)
    if '<<' not in folded or not patterns.STDIN_CREDENTIAL_COMMAND.search(folded):
        return raw

    def body_start(offset):
        # A backslash in a shell comment does not continue the header.
        while True:
            argument = patterns.SHELL_ARGUMENT.match(folded, offset)
            if argument is not None:
                if argument['word'].startswith('#'):
                    return raw.find('\n', to_raw(argument.start('word'))) + 1
                offset = argument.end()
            elif operator := patterns.SHELL_HEADER_OPERATOR.match(folded, offset):
                offset = operator.end()
            else:
                newline = folded.find('\n', offset)
                return to_raw(newline) + 1 if newline != -1 else 0

    def redact_bodies(command_start, redirects, reads_password):
        segment_start, prefix = _shell_input_prefix(folded, command_start)
        heredocs = []
        for redirect in prefix:
            if redirect['operator'] in {'<<', '<<-'}:
                target = patterns.SHELL_ARGUMENT.match(folded, redirect.end(), command_start)
                if target is not None:
                    heredocs.append((redirect['operator'], target, redirect.start() >= segment_start))
        heredocs.extend((operator, target, True) for operator, target in redirects if operator in {'<<', '<<-'})
        if not heredocs:
            return
        start = body_start(heredocs[-1][1].end())
        if not start:
            return
        for operator, target, applies in heredocs:
            word = target['word']
            pattern = patterns.heredoc_end_pattern(_shell_word_text(word), strip_tabs=operator == '<<-')
            body = raw[start:]
            quoted = any(char in word for char in "'\"\\")
            if quoted:
                def body_offset(offset):
                    return offset
            else:
                body, body_offset = _fold_with_offsets(body, patterns.HEREDOC_CONTINUATION, 'continuation')
            closing = pattern.search(body)
            end = closing.start() if closing else len(body)
            raw_end = start + body_offset(end)
            if applies and reads_password and start < raw_end:
                yield start, raw_end, '[redacted]\r\n' if raw[:raw_end].endswith('\r\n') else '[redacted]\n'
            elif applies and not reads_password:
                content = body[:end]
                if not quoted:
                    content, input_offset = _fold_with_offsets(content, patterns.HEREDOC_LITERAL_ESCAPE, 'escape')
                for begin, stop, replacement in _redis_interactive_edits(content):
                    if not quoted:
                        begin, stop = body_offset(input_offset(begin)), body_offset(input_offset(stop))
                    yield start + begin, start + stop, replacement
            if not closing:
                break
            start += body_offset(closing.end()) + 1

    edits = []

    def collect(command_start, redirects, reads_password):
        edits.extend(redact_bodies(command_start, redirects, reads_password))

    # This pass handles only bodies. Regular CLI arguments are handled after folding.
    for command in patterns.STDIN_CREDENTIAL_COMMAND.finditer(folded):
        edit = _redis_cli_edits if command['redis'] else _registry_login_edits
        for _ in edit(folded, command, collect_heredocs=collect):
            pass
    return _apply_redactions(raw, edits)


def _redact_sqlcmd_environment(text):
    edits = []
    for candidate in patterns.SQLCMD_SET_START.finditer(text):
        begin = candidate.start()
        line_start = max(text.rfind('\n', 0, begin), text.rfind('\r', 0, begin)) + 1
        command_start, _ = _shell_prefix_redirects(text, line_start, begin)
        if patterns.SQLCMD_SET_PREFIX.fullmatch(text[command_start:begin].strip()):
            if assignment := patterns.SQLCMD_SET_PASSWORD.match(text, begin):
                edits.append((begin, assignment.end(), '[redacted]'))

    text = _apply_redactions(text, edits)
    if not patterns.SQLCMD_ENV_ASSIGNMENT.search(text):
        return text

    edits = []
    quotes = (token for token in patterns.SHELL_COMMAND_TOKEN.finditer(text) if token[0][0] in "'\"\x60")
    quote = next(quotes, None)
    for assignment in patterns.SQLCMD_ENV_ASSIGNMENT.finditer(text):
        position = assignment.start()
        while quote and quote.end() <= position:
            quote = next(quotes, None)
        if quote and quote.start() < position:
            # Keep quote boundaries around text embedded in a query.
            if value := patterns.SQLCMD_ENV_PASSWORD.match(text, position, quote.end() - 1):
                edits.append((position, value.end(), '[redacted]'))
        elif value := patterns.SHELL_ARGUMENT.match(text, assignment.end()):
            edits.append((position, _shell_secret_end(text, *value.span('word')), '[redacted]'))
    return _apply_redactions(text, edits)


def _redact_shell_credentials(text):
    text = _redact_sqlcmd_environment(text)
    edits = []
    for source in patterns.CREDENTIAL_COMMAND.finditer(text):
        if source['sshpass']:
            edits.extend(_sshpass_option_edits(text, source.end()))
        elif source['aws']:
            edits.extend(_aws_configure_edits(text, source.end()))
        elif source['mysql']:
            executable = source['mysql'].rstrip("\"'").removesuffix('.exe')
            edits.extend(_mysql_password_edits(text, source.end(), executable))
        elif source['sqlcmd']:
            edits.extend(_sqlcmd_password_edits(text, source.end()))
        elif source['redis']:
            edits.extend(_redis_cli_edits(text, source))
        elif source['registry']:
            edits.extend(_registry_login_edits(text, source))
        else:
            value = patterns.SHELL_ARGUMENT.match(text, source.start() if source['env_quote'] else source.end())
            if value is not None:
                edits.append((source.start(), _shell_secret_end(text, *value.span('word')), '[redacted]'))
    return _apply_redactions(text, edits)


def _excerpt(raw, *, limit=_EXCERPT_LIMIT):
    # Find block boundaries on physical lines. A fold can create a false delimiter.
    protected = patterns.CREDENTIAL_HEREDOC.sub('[redacted]', raw)
    protected = patterns.ARMORED_CREDENTIAL.sub('[redacted]', protected)
    protected = patterns.TRIPLE_QUOTED_CREDENTIAL.sub(_redact_multiline_quote, protected)
    protected = _redact_shell_heredocs(protected)
    folded = patterns.SHELL_CONTINUATION.sub('', protected)
    # A credential substitution can contain nested commands and multiple heredocs.
    scrubbed = patterns.SHELL_CREDENTIAL_SUBSTITUTION.sub('[redacted]', folded)
    scrubbed = _redact_yaml_anchor_graph(scrubbed)
    scrubbed = _redact_yaml_flow_credentials(scrubbed)
    scrubbed = _redact_json_credentials(scrubbed)
    scrubbed = _redact_toml_credentials(scrubbed)
    scrubbed = _redact_shell_credentials(scrubbed)
    scrubbed = patterns.QUOTED_CONFIG_CREDENTIAL.sub(_redact_multiline_quote, scrubbed)
    scrubbed = patterns.XML_CREDENTIAL.sub('[redacted]', scrubbed)
    scrubbed = _redact_config_fields(scrubbed)
    netrc_password = patterns.NETRC_PASSWORD if patterns.NETRC_HINT.search(scrubbed) else patterns.NETRC_PASSWORD_LINE
    scrubbed = netrc_password.sub('[redacted]', scrubbed)
    scrubbed = patterns.ODBC_CREDENTIAL.sub('[redacted]', scrubbed)
    scrubbed = patterns.PGPASS_RECORD.sub('[redacted]', scrubbed)
    scrubbed = patterns.QUERY_CLUSTER.sub(_redact_signed_query, scrubbed)
    scrubbed = patterns.COMPACT_CREDENTIAL.sub(_redact_compact_credential, scrubbed)
    scrubbed = patterns.RAW_CREDENTIAL.sub('[redacted]', scrubbed)
    scrubbed = patterns.ARCHIVE_SECRET.sub('[redacted]', scrubbed)
    if patterns.CURL_COMMAND.search(folded):
        # Keep command matching separate so every short option can be redacted.
        scrubbed = patterns.CURL_SECRET.sub('[redacted]', scrubbed)
    scrubbed = _redact_private_values(scrubbed)
    if protected == raw and scrubbed == folded and not SECRET.search(scrubbed):
        scrubbed = raw
    return SECRET.sub('[redacted]', scrubbed.strip())[:limit]


def _holdout_text(raw):
    return patterns.HOLDOUT_NONWORD.sub(' ', TOPIC_TAG.sub('', raw).casefold()).strip()


def _holdout_terms(cases):
    ids = {case['id'] for case in cases}
    prompts = {prompt for case in cases for prompt in [case['prompt'], *(case.get('trigger_negatives') or ())]
               if isinstance(prompt, str) and prompt.strip()}
    return ids, {_holdout_text(text) for prompt in prompts for text in _spellings(prompt)} - {''}


def _matches_holdout(fields, ids, prompts):
    for field in fields:
        for spelling in _spellings(field):
            if ids.intersection(CASE_TAG.findall(spelling)):
                return True
            text = f' {_holdout_text(spelling)} '
            if any(f' {prompt} ' in text for prompt in prompts):
                return True
    return False


def _history_bindings(db, session, turns):
    names = set()
    for turn in turns:
        if session.get('harness') == 'hermes':
            binding = turn.get('profile_bindings')
        else:
            binding = _history_binding_map(db, session['session'], turn['id'], session.get('harness', 'codex'),
                                           names_only=True, profile=session.get('history_profile'))
        if not isinstance(binding, dict) or not binding:
            return None
        names.update(binding)
    return sorted(names)


def _history_binding_map(db, session, turn, harness='codex', *, names_only=False, profile_local=False, profile=None):
    """Return all saved skill/version bindings for one native turn."""
    # Hermes resolves replies in the original profile journal. Other clients
    # share a journal and need an explicit profile on both sides of the join.
    if harness == 'hermes':
        if not profile_local:
            return None
    elif not profile:
        return None
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'").fetchone():
        return None
    row = db.execute("SELECT seq,bindings FROM messages WHERE harness=? AND session=? AND turn=? "
                     "AND role='assistant'", (harness, session, turn)).fetchone()
    if row and profile is not None:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_message_profiles'").fetchone():
            return None
        if not db.execute("SELECT 1 FROM history_message_profiles WHERE seq=? AND profile=?",
                          (row['seq'], profile)).fetchone():
            return None
    try:
        bindings = json.loads(row['bindings']) if row else None
        if not isinstance(bindings, dict) or not bindings:
            return None
        for name, version in bindings.items():
            safe_id(name)
            if not names_only and (not isinstance(version, str) or len(version) != 64
                                   or not set(version).issubset('0123456789abcdef')):
                return None
    except (TypeError, ValueError):
        return None
    return bindings


def repeated_bindings_match(config, db, rows, *, publishing=False):
    """Check bound versions again before a paired lesson runs or publishes.

    A shared Hermes message can be a stub. Resolve native UIDs in the
    original profile and load its current receipts in one pass per source.
    """
    excluded = set(config.get('excluded_skills', ()))
    hermes = {}
    bindings = {}
    try:
        for row in rows:
            if row['harness'] == 'hermes':
                if not excluded and row['kind'] != 'correction' and not publishing:
                    continue
                details = json.loads(row['details'])
                source = resolve_source(config, 'hermes', details.get('history_profile'))
                hermes.setdefault(source, []).append((row, details))
            else:
                bindings[row['id']] = _history_binding_map(
                    db, row['session'], row['turn'], row['harness'],
                    profile=json.loads(row['details']).get('history_profile'))
        for source, pairs in hermes.items():
            current = _read_history({**config, 'history_source': source},
                                    [row['session'] for row, _ in pairs], [row['turn'] for row, _ in pairs])
            by_id = {(s['session'], t['id']): (s, t) for s in current for t in s['turns']}
            for row, details in pairs:
                session, turn = by_id[row['session'], row['turn']]
                if _history_proof(session, turn, turn)['history_digest'] != details.get('history_digest'):
                    return False
                bindings[row['id']] = turn.get('profile_bindings')
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, RuntimeError):
        return False
    for row in rows:
        binding = bindings.get(row['id'])
        if excluded and (not binding or excluded.intersection(binding)):
            return False
        if publishing or row['kind'] == 'correction':
            if not row['skill'] or binding != {row['skill']: row['version']}:
                return False
    return True


def _history_proof(session, anchor, feedback):
    """Distinguish changes beyond the excerpt limit without retaining full messages."""
    fields = [session['session'], anchor['id'], feedback['id'], anchor['user'], anchor['assistant'],
              feedback['user'], feedback['assistant']]
    if not session.get('history_profile'):
        return {}
    if session.get('harness') == 'hermes':
        fields.extend((anchor.get('assistant_uid'), feedback.get('assistant_uid')))
    return {'history_profile': session['history_profile'], 'history_digest': _history_digest(fields)}


def _excluded_turn(db, root, session, turns):
    if (not root or session.get('harness') != 'opencode' or db is None
            or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='opencode_exclusions'").fetchone()):
        return False
    from scripts.learning_journal import _digest

    return any(db.execute('SELECT 1 FROM opencode_exclusions WHERE witness=?',
                          (_digest('excluded', str(root), 'opencode', session['session'], turn),)).fetchone()
               for turn in set(turns))


def _reserved_history(withheld, session):
    """Check all exchanges, even when only a later continuation was selected."""
    return withheld and any(withheld(
        session.get('harness', 'codex'), session['session'], (turn.get('user'), turn.get('assistant')),
        turn=turn.get('live_turn') or turn['id']) for turn in session['turns'])


def history_observations(sessions, turn_ids=(), *, holdout=(), excluded=(), db=None, root=None, skipped=None):
    """Keep exact durable owner rules and selected context with native provenance."""
    from scripts.learning_followup_holdout import protected
    withheld = protected(db)
    selected = set(turn_ids)
    found = set()
    observations = []
    inspected = 0
    skipped = skipped if skipped is not None else {}
    heldout_ids, heldout_prompts = _holdout_terms(holdout)
    kept_holdout = sorted(holdout_identities(holdout))
    for session in sessions:
        held_session = _reserved_history(withheld, session)
        previous = None
        for turn in session['turns']:
            turn_id = turn['id']
            raw = turn['user'].strip()
            excerpt = _excerpt(raw)
            if not selected or turn_id in selected:
                if selected and turn_id in found:
                    raise ValueError('A selected turn is ambiguous across the native sessions')
                found.add(turn_id)
                inspected += 1
                teaching = historical_teaching_kind(excerpt) if excerpt and excerpt == raw else None
                if excerpt and (teaching or selected):
                    # A standalone rule needs only its teaching turn. For selected
                    # context, keep the preceding exchange as dialogue, not proof.
                    anchor = turn if teaching else (previous or turn)
                    prompt = excerpt if anchor is turn else _excerpt(anchor['user'])
                    key = prompt_key(prompt)
                    if not key and anchor is not turn:
                        anchor, prompt = turn, excerpt
                        key = prompt_key(prompt)
                    if not key:
                        previous = turn
                        continue
                    answer = '' if teaching else anchor['assistant']
                    source = (anchor['user'], raw, answer)
                    control_fields = source + (turn['assistant'],)
                    if teaching and previous is not None:
                        control_fields += (previous['user'], previous['assistant'])
                    bindings = _history_bindings(db, session, (anchor, turn)) if excluded else None
                    blocked = None
                    if (_excluded_turn(db, root, session, (anchor['id'], turn_id))
                            or (excluded and (not bindings or set(excluded).intersection(bindings)))):
                        blocked = 'excluded_or_unproven'
                    elif (held_session or (holdout and _matches_holdout(control_fields, heldout_ids, heldout_prompts))
                          or (withheld and withheld(session.get('harness', 'codex'), session['session'], control_fields,
                                                    turn=turn.get('live_turn') or turn_id))):
                        blocked = 'protected'
                    if blocked:
                        skipped[blocked] = skipped.get(blocked, 0) + 1
                        previous = turn
                        continue
                    # Preserve the existing holdout identities before the history
                    # redactor and excerpt limit change the journal text.
                    # Standalone rules and paired reviews share a canonical
                    # correction. Keep the answer hash, never its raw text.
                    source_keys = ([prompt_key(raw), prompt_key(turn['assistant'])] if teaching == 'correction'
                                   else [prompt_key(value) for value in source])
                    topic = topic_for(prompt, excerpt) or f'conversation-{key[:16]}'
                    observations.append({
                        'harness': session.get('harness', 'codex'), 'live_turn': turn.get('live_turn'),
                        'session': session['session'], 'turn': anchor['id'], 'feedback_turn': turn_id,
                        'topic': topic, 'excerpt': excerpt,
                        'details': {**_history_proof(session, anchor, turn),
                                    'prompt': prompt, 'answer': _excerpt(answer),
                                    'review_turn': turn_id, 'history_import': True,
                                    'history_prompt_keys': source_keys,
                                    'history_holdout': kept_holdout, 'history_bindings': bindings,
                                    'historical_context': teaching != 'correction'},
                    })
            previous = turn
    if selected - found:
        raise ValueError('A selected turn is missing or incomplete in the selected native sessions')
    return observations, inspected


def _approved_scope(project, *, require_codex=False):
    root = Path(project).resolve(strict=True)
    config = config_for(root, trusted_internal=True)
    if (not config or config['root'] != root or 'sessions' not in config['sources']
            or not (config.get('automation') or {}).get('reflect')
            or config['automation_needs_approval']):
        raise ValueError('History import needs current session and Reflect approval for the exact Learning scope')
    if require_codex and 'codex' not in config['automation']['harnesses']:
        raise ValueError('History import needs an enrolled Codex harness in this Learning scope')
    if automation_approval(config) != config.get('automation_inputs'):
        raise ValueError('History import needs current session and Reflect approval for the exact Learning scope')
    return config


def _scope(project, *, source=None, profile=None):
    # The legacy implicit Codex command still requires Codex enrollment.
    config = _approved_scope(project, require_codex=source is None)
    if source == 'codex' and source not in config['automation']['harnesses'] and profile is None:
        raise ValueError('Select the standard Codex profile explicitly for a different Learning runtime')
    try:
        selected = approved_source(config, source or 'codex', profile)
    except (OSError, ValueError) as error:
        raise HistoryRejected('profile_rejected', 'Check the local profile path and its enrollment') from error
    return {**config, 'history_source': selected}


def _check_session_scope(config, cwd):
    native = config_for(cwd, trusted_internal=True)
    if not native or any(native[key] != config[key] for key in ('root', 'scope', 'fingerprint')):
        raise HistoryRejected('scope_mismatch', 'Session belongs to a different or disabled Learning scope')


def _observations_for(config, db, sessions, turn_ids, preview):
    skipped = {}
    observations, inspected = history_observations(
        sessions, turn_ids, holdout=_holdout_cases(config, db), excluded=config.get('excluded_skills', ()),
        db=db, root=config['root'], skipped=skipped,
    )
    other = inspected - len(observations) - sum(skipped.values())
    if other:
        skipped['no_reusable_input'] = other
    report = {'sessions': len(sessions), 'completed_turns_considered': inspected, 'skipped': skipped,
              'explicit_rules': sum(not item['details']['historical_context'] for item in observations),
              'contextual_turns': sum(item['details']['historical_context'] for item in observations),
              'preview': preview}
    return observations, report


def _same_history_source(existing, item, details, kind, witness):
    """Allow a proof refresh only for the unchanged native observation."""
    if existing['witness'] != witness or existing['kind'] != kind:
        return False
    try:
        saved = json.loads(existing['details'])
    except (TypeError, ValueError):
        return False
    feedback_key = 'history_feedback_turn' if kind == 'historical_context' else 'review_turn'
    if (not isinstance(saved, dict) or saved.get('history_import') is not True
            or any(saved.get(key) != details.get(key)
                   for key in ('history_prompt_keys', feedback_key, 'history_profile', 'history_digest'))):
        return False
    # A full native source match can renew an older context check when only
    # the masking changed. Never change its stored text or promote its kind.
    remask = kind == 'historical_context' and details.get('history_profile') and details.get('history_digest')
    fields = ((existing['excerpt'], item['excerpt']), (saved.get('prompt'), details['prompt']),
              (saved.get('answer'), details['answer']))
    return all(old == new or (remask and isinstance(old, str) and '[redacted]' in new and _excerpt(old) == new)
               for old, new in fields)


def _prior_observation(db, harness, session, feedback, profile, witness, live_turn=None):
    # Replays take the existing unique witness index, even for long sessions.
    exact = db.execute('SELECT * FROM observations WHERE witness=? AND harness=? AND session=?',
                       (witness, harness, session)).fetchone()
    if exact:
        return exact
    # A live correction can reference a different anchor. Archived deliveries
    # keep the native IDs, with a separate witness namespace for each profile.
    return db.execute("""
        SELECT * FROM observations WHERE harness=? AND session=?
          AND kind IN ('correction','success','failure','historical_context')
          AND (json_extract(details,'$.history_profile') IS NULL
               OR json_extract(details,'$.history_profile') = ?)
          AND (json_extract(details,'$.review_turn') = ?
               OR json_extract(details,'$.history_feedback_turn') = ?
               OR (json_extract(details,'$.history_profile') IS NULL
                   AND json_extract(details,'$.review_turn') = ?))
        ORDER BY id LIMIT 1
    """, (harness, session, profile, feedback, feedback, live_turn)).fetchone()


def _history_event(details, feedback):
    profile = details.get('history_profile')
    return [profile, feedback] if profile else feedback


def _store_observations(db, observations, *, deliveries=None):
    # Build lazily on the first write. Ordinary sessions and previews do not
    # need to index old data for an optional archive lookup.
    db.execute("CREATE INDEX IF NOT EXISTS observation_history_sources ON observations(harness,session) "
               "WHERE kind IN ('correction','success','failure','historical_context')")
    inserted = 0
    queued_ids = set()
    for item in observations:
        harness = item.get('harness', 'codex')
        session, turn, feedback = item['session'], item['turn'], item['feedback_turn']
        details = dict(item['details'])
        kind = 'historical_context' if details['historical_context'] else 'correction'
        if kind == 'historical_context':
            # Older workers must not mistake archived context for live owner feedback.
            details['history_feedback_turn'] = details.pop('review_turn')
        event = _history_event(details, feedback)
        witness = json.dumps([harness, session, turn, event, kind])
        existing = _prior_observation(db, harness, session, feedback, details.get('history_profile'),
                                      witness, item.get('live_turn'))
        if existing and not _same_history_source(existing, item, details, kind, witness):
            if deliveries is not None:
                saved = json.loads(existing['details'])
                status = ('already_captured' if not saved.get('history_import') else
                          'legacy' if not saved.get('history_digest') else 'source_changed')
                deliveries.append({'status': status})
            continue
        if not existing:
            inserted += write_observation(
                db, harness, session, turn, event, kind, item['topic'],
                f'prompt:{details["history_prompt_keys"][0]}', excerpt=item['excerpt'], details=details,
            )
        else:
            saved_details = json.loads(existing['details'])
            changed = False
            if saved_details.get('history_holdout') != details['history_holdout']:
                saved_details['history_holdout'] = details['history_holdout']
                changed = True
            bindings = details.get('history_bindings')
            if (isinstance(bindings, list) and bindings
                    and all(isinstance(name, str) for name in bindings)
                    and saved_details.get('history_bindings') != bindings):
                # history_observations only supplies bindings after checking
                # the current native assistant turns for this unchanged source.
                saved_details['history_bindings'] = bindings
                changed = True
            if changed:
                # Refresh checked proofs alone; keep the observation and queue identity.
                db.execute('UPDATE observations SET details=? WHERE id=?',
                           (json.dumps(saved_details, ensure_ascii=False), existing['id']))
        row = db.execute('SELECT * FROM observations WHERE witness=?', (witness,)).fetchone()
        # Repeated review can add a verified skill to a previously unbound
        # rule. Keep the original queue identity across that enrichment.
        queued = None
        if existing and row['skill']:
            original = witness_key({**dict(row), 'skill': None, 'version': None})
            queued = db.execute(
                "SELECT id,status,row_ids FROM after_turn_queue WHERE witness IN (?,?) "
                "ORDER BY row_ids=? DESC,id LIMIT 1",
                (original, witness_key(row), json.dumps([row['id']]))).fetchone()
        if queued is None:
            enqueue_observations(db, [row], allowed_hermes_turns={feedback} if harness == 'hermes' else None)
            queued = db.execute("SELECT id,status,row_ids FROM after_turn_queue WHERE witness=?",
                                (witness_key(row),)).fetchone()
        # A lesson can share its content witness with another observation.
        # Resume only work owned by this exact row.
        owned = queued and queued['row_ids'] == json.dumps([row['id']])
        if owned and queued['status'] in ('pending', 'running'):
            queued_ids.add(queued['id'])
        if deliveries is not None:
            delivery = {'status': 'duplicate' if existing else 'inserted'}
            if owned:
                delivery['queue_id'] = queued['id']
            elif queued and not existing:
                delivery['status'] = 'shared_lesson'
            deliveries.append(delivery)
    return inserted, sorted(queued_ids)


def _read_history(config, session_ids, turn_ids, *, include_owner_input=False):
    return read_sessions(config, config.get('history_source'), session_ids, turn_ids,
                         scope_check=lambda cwd: _check_session_scope(config, cwd),
                         include_owner_input=include_owner_input)


def _archived_owner_sources(db, lesson):
    ids = json.loads(lesson['source_rows'])
    if not isinstance(ids, list) or not ids or any(type(value) is not int for value in ids):
        raise ReviewConflict('The original Reflect observations are unavailable')
    rows = db.execute('SELECT * FROM observations WHERE id IN (SELECT value FROM json_each(?))',
                      (lesson['source_rows'],)).fetchall()
    if len(rows) != len(set(ids)):
        raise ReviewConflict('The original Reflect observations are unavailable')
    return [(row, details) for row in rows if (details := json.loads(row['details'])).get('history_import') is True
            or row['kind'] == 'historical_context']


def _check_owner_inputs(inputs, turn_id, rule):
    source = [item for item in inputs if item['turn'] == turn_id]
    if len(source) != 1 or (source[0]['text'] or '').strip() != rule:
        raise ReviewConflict('The original archived owner instruction changed or is ambiguous')
    # A short acknowledgement can confirm an intervening withdrawal. Require
    # the last owner input to be the original instruction or its exact restatement.
    if (inputs[-1]['text'] or '').strip() != rule:
        raise ReviewConflict('A later owner turn withdrew or left the archived rule unconfirmed')


def _legacy_candidate_may_include_archived_prior(db, current_row):
    """Check legacy lineage through the exact four-row same-topic prompt windows."""
    try:
        lesson = json.loads(current_row['lesson'])
        if not isinstance(lesson, dict):
            raise ValueError('lesson is not an object')
    except (KeyError, TypeError, ValueError) as error:
        raise ReviewConflict('The original Reflect lesson is unavailable; re-reflect before publication') from error
    if lesson.get('archived_prior_lineage_checked') is True:
        return False

    def previous_rows(row_id):
        return db.execute(
            'SELECT rowid, topic, lesson, source_rows FROM learning_lessons '
            'WHERE topic=? AND rowid < ? ORDER BY rowid DESC LIMIT 4',
            (current_row['topic'], row_id),
        ).fetchall()

    pending = list(previous_rows(current_row['rowid']))
    seen = set()

    while pending:
        prior = pending.pop()
        row_id = prior['rowid']
        if row_id in seen:
            continue
        seen.add(row_id)
        try:
            prior_lesson = json.loads(prior['lesson'])
            if not isinstance(prior_lesson, dict):
                raise ValueError('lesson is not an object')
            if not prior_lesson.get('rule'):
                continue
            archived = _archived_owner_sources(db, prior)
            review_only = _lesson_review_only_historical_ids(db, prior)
        except (KeyError, TypeError, ValueError) as error:
            raise ReviewConflict(
                'Legacy Reflect prior lineage is missing or ambiguous; re-reflect before publication') from error
        if archived or review_only:
            return True
        if prior_lesson.get('archived_prior_lineage_checked') is not True:
            pending.extend(previous_rows(row_id))
    return False


def require_known_prior_lineage(db, lesson):
    if _legacy_candidate_may_include_archived_prior(db, lesson):
        raise ReviewConflict(
            'This legacy Reflect candidate may include an archived prior rule; re-reflect it before publication')


def _require_repeated_publication_scope(db, config, saved, seed_id, archived, sessions):
    from scripts.learning_after_turn import REPEATED_WITNESS_PREFIX
    from scripts.learning_reflection import repeated_change_review_reason

    seed = db.execute('SELECT topic,lesson,source_rows FROM learning_lessons WHERE id=?', (seed_id,)).fetchone()
    queued = db.execute('SELECT topic,row_ids FROM after_turn_queue WHERE witness=?',
                        (REPEATED_WITNESS_PREFIX + seed_id,)).fetchone()
    ids = {row['id'] for row, _ in archived}
    if (not seed or not queued or seed['topic'] != saved['topic'] or queued['topic'] != saved['topic']
            or ids != set(json.loads(saved['source_rows'])) or ids != set(json.loads(seed['source_rows']))
            or ids != set(json.loads(queued['row_ids']))):
        raise ReviewConflict('The repeated lesson no longer matches its complete archived source set')
    seed_lesson = json.loads(seed['lesson'])
    if seed_lesson.get('historical_context_review_only') is not False or seed_lesson.get('queue_blocked_reason'):
        raise ReviewConflict('The repeated lesson does not have current owner teaching approval')
    pairs = {(row['session'], row['turn']) for row, _ in archived}
    evidence = _repeated_evidence(config, db, sessions, {turn for _, turn in pairs})
    if len(pairs) < 2 or {(item['session'], item['turn']) for item in evidence} != pairs:
        raise ReviewConflict('The repeated lesson no longer passes the current holdout and exclusions')
    bindings = {(row['session'], row['turn']): {row['skill']: row['version']} for row, _ in archived}
    if any(item['history_bindings'] != bindings[(item['session'], item['turn'])] for item in evidence):
        raise ReviewConflict('The repeated owner instruction no longer has its exact native skill binding')
    if reason := repeated_change_review_reason(json.loads(saved['lesson']), [row for row, _ in archived]):
        raise ReviewConflict(reason)


def _verify_owner_sources(config, archived):
    """Re-open each exact local source. Neither the caller nor the model chooses the profile."""
    groups = {}
    for row, details in archived:
        source = resolve_source(config, row['harness'], details.get('history_profile'))
        groups.setdefault(source, []).append((row, details))
    sessions = []
    for source, rows in groups.items():
        current = _read_history({**config, 'history_source': source}, [row['session'] for row, _ in rows],
                                [row['turn'] for row, _ in rows], include_owner_input=True)
        native = {s['session']: s for s in current}
        for row, details in rows:
            session = native[row['session']]
            _check_owner_inputs(session['owner_inputs'], row['turn'], row['excerpt'])
            if details.get('history_profile'):
                matches = [turn for turn in session['turns'] if turn['id'] == row['turn']]
                if (len(matches) != 1
                        or _history_proof(session, matches[0], matches[0])['history_digest'] != details.get('history_digest')):
                    raise ReviewConflict('The original archived teaching turn changed')
        sessions.extend(current)
    return sessions


def require_current_archive_consent(project_root, state_dir, record):
    """Re-read every archived owner source locally at the final write boundary."""
    lesson_id = (record.get('lesson') or {}).get('lesson_id')
    if not lesson_id:
        return
    try:
        journal = Path(state_dir) / 'journal.sqlite'
        with closing(sqlite3.connect(journal.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            saved = db.execute('SELECT rowid, topic, lesson, source_rows FROM learning_lessons WHERE id=? AND candidate_id=?',
                               (lesson_id, record['id'])).fetchone()
            if saved is None:
                raise ReviewConflict('The reflected candidate is missing its original lesson')
            saved_lesson = json.loads(saved['lesson'])
            repeated_seed_id = saved_lesson.get('repeated_lesson_id') if isinstance(saved_lesson, dict) else None
            archived = _archived_owner_sources(db, saved)
            require_known_prior_lineage(db, saved)
        if not archived:
            if repeated_seed_id:
                raise ReviewConflict('The repeated lesson is missing its archived owner teaching')
            return
        for row, details in archived:
            if repeated_seed_id and not details.get('history_profile'):
                raise ReviewConflict('The repeated lesson lacks an original history profile')
            if (row['kind'] != 'correction' or row['harness'] not in SOURCES
                    or details.get('historical_context') is not False or details.get('review_turn') != row['turn']
                    or not historical_rule(row['excerpt'])):
                raise ReviewConflict('The archived lesson lacks an explicit durable owner instruction')

        config = _approved_scope(project_root)
        operation = 'improve' if record['kind'] == 'revision' else 'create'
        checked_policy = (record.get('basic_checks') or {}).get('policy_hash')
        if (Path(state_dir) != config['state'] or not config['automation'].get('auto_apply')
                or not config['automation'].get(operation)
                or (checked_policy is not None and checked_policy != config['fingerprint'])):
            raise ReviewConflict('Automatic publication is no longer approved for this archived lesson')
        sessions = _verify_owner_sources(config, archived)
        latest = _approved_scope(project_root)
        for row, details in archived:
            resolve_source(latest, row['harness'], details.get('history_profile'))
        if (latest['fingerprint'] != config['fingerprint']
                or latest['automation_inputs'] != config['automation_inputs']):
            raise ReviewConflict('Learning approval changed while checking archived owner consent')
        require_allowed_turns(latest, archived_opencode_turns(archived))
        if repeated_seed_id:
            with closing(sqlite3.connect(journal.as_uri() + '?mode=ro', uri=True)) as db:
                db.row_factory = sqlite3.Row
                _require_repeated_publication_scope(db, latest, saved, repeated_seed_id, archived, sessions)
    except ReviewConflict:
        raise
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, RuntimeError) as error:
        raise ReviewConflict('Unable to verify current owner consent in the native archived session') from error


def _repeated_evidence(config, db, sessions, turn_ids):
    """Pair only the selected native request and its own final answer."""
    from scripts.learning_followup_holdout import protected
    withheld = protected(db, config)
    holdout = _holdout_cases(config, db)
    heldout_ids, heldout_prompts = _holdout_terms(holdout)
    excluded = set(config.get('excluded_skills', ()))
    selected = {}
    for session in sorted(sessions, key=lambda source: source['session']):
        for turn in session['turns']:
            turn_id = turn['id']
            if turn_id not in turn_ids:
                continue
            if turn_id in selected:
                raise ValueError('A selected turn is ambiguous across the native sessions')
            selected[turn_id] = (session, turn)
    if set(selected) != set(turn_ids):
        raise ValueError('A selected turn is missing or incomplete in the selected native sessions')

    evidence = []
    held_sessions = {id(s) for s in sessions if _reserved_history(withheld, s)}
    for turn_id, (session, turn) in selected.items():
        session_id = session['session']
        harness = session.get('harness', 'codex')
        if id(session) in held_sessions:
            continue
        if _excluded_turn(db, config['root'], session, (turn_id,)):
            continue
        bindings = (turn.get('profile_bindings') if harness == 'hermes'
                    else _history_binding_map(db, session_id, turn_id, harness,
                                              profile=session.get('history_profile')))
        if excluded and (not bindings or excluded.intersection(bindings)):
            continue
        if _matches_holdout((turn['user'], turn['assistant']), heldout_ids, heldout_prompts):
            continue
        request = _excerpt(turn['user'], limit=_PAIRED_EXCERPT_LIMIT)
        outcome = _excerpt(turn['assistant'], limit=_PAIRED_EXCERPT_LIMIT)
        if request and outcome:
            evidence.append({'id': len(evidence) + 1, 'session': session_id, 'turn': turn_id,
                             'request': request, 'outcome': outcome,
                             'harness': harness, 'live_turn': turn.get('live_turn'),
                             **_history_proof(session, turn, turn),
                             'request_raw': turn['user'], 'history_holdout': sorted(holdout_identities(holdout)),
                             'outcome_raw': turn['assistant'],
                             'history_bindings': bindings})
    return evidence


def _history_digest(payload):
    return sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _reflect_repeated_history(config, db, sessions, turn_ids):
    from scripts.learning_history_repeated import (enqueue_repeated_lessons,
                                                   restore_repeated_citations,
                                                   review_repeated,
                                                   save_repeated_lessons)

    evidence = _repeated_evidence(config, db, sessions, turn_ids)
    report = {'sessions': len(sessions), 'completed_turns_considered': len(turn_ids),
              'eligible_turns': len(evidence), 'lessons': []}
    if len(evidence) < 2:
        return {**report, 'status': 'not_enough_evidence'}

    identity_evidence = [{key: item[key] for key in ('id', 'session', 'turn', 'request', 'outcome')}
                         for item in evidence]
    # Only the local cache key carries profile and content proofs.
    source = config.get('history_source')
    if source:
        for record, item in zip(identity_evidence, evidence):
            record.update(profile=source.identity, digest=item['history_digest'])
    identity = _history_digest(['repeated-history-v1', str(config['root']), config['fingerprint'], identity_evidence])
    db.execute(_REPEATED_REVIEW_SCHEMA)
    previous = db.execute('SELECT result FROM learning_repeated_history WHERE id=?', (identity,)).fetchone()
    if previous:
        saved = json.loads(previous['result'])
        lessons = restore_repeated_citations(db, saved['lessons'], evidence)
        report['status'] = 'already_reflected'
    else:
        model_evidence = [{key: item[key] for key in ('id', 'session', 'turn', 'request', 'outcome')}
                          for item in evidence]
        from scripts.history_sources import guard_sources
        from scripts.runtime import model_inputs

        with TemporaryDirectory(prefix='repeated-history-', dir=config['state']) as temporary, model_inputs():
            checked_turns = {}
            if config.get('history_source'):
                source = config['history_source']
                if source.name == 'opencode':
                    for item in evidence:
                        checked_turns.setdefault(item['session'], set()).add(item['turn'])
                guard_sources(config, {(source.name, source.identity)}, opencode=checked_turns)
            lessons = review_repeated(config, model_evidence, Path(temporary) / 'reflector')
        _require_unchanged_history_scope(config)
        require_allowed_turns(config, checked_turns)
        lessons = save_repeated_lessons(db, identity, evidence, lessons, digest=_history_digest,
                                        excerpt_limit=_EXCERPT_LIMIT, source_kind=_REPEATED_SOURCE_KIND)
        report['status'] = 'done'
        db.execute('INSERT INTO learning_repeated_history VALUES (?,?)',
                   (identity, json.dumps({**report, 'review_id': identity, 'lessons': lessons}, ensure_ascii=False)))
    # Also backfill exact corrections on a cache hit after re-reading and
    # checking the current native source turns above.
    if previous:
        lessons = save_repeated_lessons(db, identity, evidence, lessons, digest=_history_digest,
                                        excerpt_limit=_EXCERPT_LIMIT, source_kind=_REPEATED_SOURCE_KIND)
    report.update(review_id=identity, lessons=lessons)
    links, queue_ids = enqueue_repeated_lessons(db, lessons)
    report['lesson_links'] = links
    db.commit()
    report['_queue_ids'] = queue_ids
    return report


def _require_unchanged_history_scope(config, *, shared=False):
    source = config.get('history_source')
    if shared:
        current = _approved_scope(config['root'])
    else:
        current = (_scope(config['root'], source=source.name, profile=source.profile) if source
                   else _scope(config['root']))
    if current['fingerprint'] != config['fingerprint'] or current['automation_inputs'] != config['automation_inputs']:
        raise ValueError('Learning approval changed while reading historical sessions')
    return current


def import_history(project, session_ids, *, turn_ids=(), source=None, profile=None,
                   preview=False, run=False, reflect_repeated=False):
    from scripts.learning_worker import project_lock, work_imported_history

    if reflect_repeated and (preview or run or not 2 <= len(set(turn_ids)) <= _MAX_REPEATED_TURNS
                             or len(turn_ids) != len(set(turn_ids))):
        raise ValueError(f'Repeated reflection requires 2–{_MAX_REPEATED_TURNS} distinct selected turns in its own mode')
    if preview and run:
        raise ValueError('History preview cannot run Reflect')
    config = (_scope(project, source=source, profile=profile) if source is not None or profile is not None
              else _scope(project))
    selected = config.get('history_source')
    if (run or reflect_repeated) and config.get('learning_permissions', {}).get('background') is False:
        raise ValueError('Background Learning is disabled by the owner')
    try:
        sessions = _read_history(config, session_ids, turn_ids)
    except HistoryRejected:
        raise
    except ValueError as error:
        raise HistoryRejected('session_rejected', str(error)) from error
    if preview:
        path = config['state'] / 'journal.sqlite'
        uri = path.as_uri() + '?mode=ro' if path.is_file() else ':memory:'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            _, report = _observations_for(config, db, sessions, turn_ids, True)
            if selected:
                _require_unchanged_history_scope(config)
            return report
    selection = selected.selected() if selected else nullcontext()
    with selection, project_lock(config), connection(config) as db:
        current = _require_unchanged_history_scope(config)
        if reflect_repeated:
            report = _reflect_repeated_history(current, db, sessions, turn_ids)
            queue_ids = report.pop('_queue_ids', [])
            for link in report.get('lesson_links', []):
                if link['queue_status'] == 'done' and link.get('batch_id') is not None:
                    link['outcome'] = {'status': 'completed', 'batch_id': link['batch_id']}
            if queue_ids:
                results = work_imported_history(current, db, queue_ids)
                report['results'] = results
                result_by_queue = {item['queue_id']: item for item in results}
                for link in report['lesson_links']:
                    result = result_by_queue.get(link['queue_id'])
                    if result is not None:
                        link['outcome'] = result
                    queued = db.execute('SELECT status,batch_id FROM after_turn_queue WHERE id=?',
                                        (link['queue_id'],)).fetchone()
                    if queued:
                        link['queue_status'] = queued['status']
                        link['batch_id'] = queued['batch_id']
            report['receipts'] = queue_receipts(db, [link['queue_id'] for link in report.get('lesson_links', [])])
            return report
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        if selected:
            current = _require_unchanged_history_scope(config)
        observations, report = _observations_for(current, db, sessions, turn_ids, False)
        if not observations:
            return report
        deliveries = []
        inserted, queue_ids = _store_observations(db, observations, deliveries=deliveries)
        for delivery, item in zip(deliveries, observations):
            delivery.update(session=item['session'], turn=item['feedback_turn'], anchor=item['turn'])
        db.commit()
        report.update(imported=inserted, queued=queue_ids, deliveries=deliveries)
        if run and queue_ids:
            current = _require_unchanged_history_scope(config)
            report['results'] = work_imported_history(current, db, queue_ids)
        report['receipts'] = queue_receipts(db, [d['queue_id'] for d in deliveries if 'queue_id' in d])
    return report
