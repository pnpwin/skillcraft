"""Regular expressions for archived dialogue filtering and redaction."""
import re

# Archive learning accepts prose and leaves structured material in the native session.
ARCHIVE_DATA_LINE = re.compile(
    r':[ \t]|^\S+ +-[\w-]+|[{};|]|<<|(?<!\S)(?:#|--(?=\s|$))|(?<!\w)[\w.-]+\s*=(?!=)\s*\S',
)
ARCHIVE_PROSE_LABEL = re.compile(r'^(?:confirmed|correction|подтверждаю|уточнение):', re.I)


# Credential fields, private values, and token formats.
PRIVATE_VALUE = re.compile(
    r'https?://[^\s<>"`]+|(?<![\w/])(?:~|/Users|/home|/private|/tmp|/var|/Volumes)/[^\s<>"`]+'
    r'|\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|\b(?:\d{1,3}\.){3}\d{1,3}\b'
    r'|\b[A-Z][A-Z0-9]{1,15}-\d{2,}\b',
    re.I,
)
# A shell argument can concatenate quoted, escaped and unquoted segments.
_QUOTED_CREDENTIAL = r"""(?:"(?:\\[\s\S]|[^"\\])*(?:"|\Z)|'[^']*(?:'|\Z))"""
_CREDENTIAL_VALUE = r'(?:' + _QUOTED_CREDENTIAL + r"""|\\[\s\S]|[^\s,;\]}'"\\])+"""
_HEADER_CREDENTIALS = r'(?:proxy-authorization|authorization|set-cookie|cookie)'
_CREDENTIAL_FIELD = (
    r'[\w.\[\]-]{0,120}(?:access[_-]?key(?:[_-]?id)?|account[_-]?key|api[_-]?key'
    r'|auth|client[_-]?secret|cookie|credentials?|(?:client[_-]?)?(?:certificate|key)[_-]?data'
    r'|pgpassword|sshpass|password|passwd|passphrase|pwd|private[_-]?key|secret(?:[_-]?(?:access[_-]?)?key)?'
    r'|(?:pre[_-]?shared|client|server|encryption|signing|ssh)[_-]?key'
    r'|shared[_-]?access[_-]?(?:key|signature)|(?:(?:access|auth|id|oauth|refresh|sas|security|session)[_-]?)?token)'
)
CREDENTIAL_NAME = re.compile(rf'(?:{_HEADER_CREDENTIALS}|{_CREDENTIAL_FIELD})', re.I)
SERIALIZED_CREDENTIAL_NAME = re.compile(rf'(?:{_HEADER_CREDENTIALS}|{_CREDENTIAL_FIELD})s?', re.I)
ARMORED_CREDENTIAL = re.compile(
    r'-----BEGIN (?P<armor>(?:[A-Z0-9 ]+ )?(?:PRIVATE|SECRET) KEY(?: BLOCK)?'
    r'|OpenVPN (?:Static key V[0-9]+|tls-crypt-v2 (?:client|server) key))-----'
    r'[\s\S]*?(?:(?<![^\r\n])[ \t]*-----END (?-i:(?P=armor))-----[ \t]*(?=[\r\n]|\Z)|\Z)'
    r'|\bPuTTY-User-Key-File-[1-9][0-9]*:[^\r\n]*[\s\S]*?(?:(?<![^\r\n])Private-(?:MAC|Hash):[^\r\n]*|\Z)'
    r'|\bLS0tLS1CRUdJ[A-Za-z0-9+/]{20,}={0,2}(?:\r?\n[ \t]*[A-Za-z0-9+/]{4,}={0,2}(?=[ \t]*["\']?[ \t]*(?:\r?\n|$)))*',
    re.I,
)
ARCHIVE_SECRET = re.compile(
    r'["\']' + _HEADER_CREDENTIALS + r'["\']\s*:\s*' + _CREDENTIAL_VALUE
    + r'|\b' + _HEADER_CREDENTIALS + r'\s*[:=][^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*'
    + r'|\b' + _CREDENTIAL_FIELD + r'["\']?\s*[:=]\s*' + _CREDENTIAL_VALUE
    + r'|(?<![\w-])--(?:api-key|bearer-token|client-secret|cookie|oauth2-bearer|password|proxy-user|token|user)(?:[ \t]+|=)'
    + _CREDENTIAL_VALUE +
    r'|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b', re.I,
)
RAW_CREDENTIAL = re.compile(
    r'(?<![\w-])(?:[A-Za-z0-9_-]{1,32}_)?eyJ(?:[A-Za-z0-9_+/-]{20,}(?:\.[A-Za-z0-9_-]*){0,4}'
    r'|[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*){2,4})={0,2}(?![\w-])'
    r'|(?<![\w-])SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{24,}(?![\w-])'
    r'|(?<![\w-])(?:bot)?[0-9]{5,16}:[A-Za-z0-9_-]{35,}(?![\w-])'
    r'|(?<![\w-])v[1-4]\.(?:local|public)\.[A-Za-z0-9_-]{20,}(?:\.[A-Za-z0-9_-]+)?(?![\w-])'
    r'|(?<![\w-])k[1-4]\.(?:local|secret)\.[A-Za-z0-9_-]{20,}(?![\w-])'
    r'|(?<![\w-])(?:[A-Za-z0-9_-]{8,32}\.)?atlasv1\.[A-Za-z0-9_-]{20,}(?![\w-])'
    r'|(?<![\w-])(?:(?:sk|rk)_(?:live|test)_|whsec_|xox[a-z]-|xapp-|gl(?:pat|rt|dt|cbt|ft|imt)-'
    r'|pypi-|npm_|hf_|GOCSPX-|do[por]_v1_|shp(?:at|ca|pa|ss)_|ops_|dckr_pat_|lin_api_|ntn_'
    r'|tskey-(?:api|auth|client|scim|webhook)-|NRAK-)[A-Za-z0-9_-]{8,}(?![\w-])'
    r'|(?<![\w-])(?:AIza[A-Za-z0-9_-]{35}|ASIA[A-Z0-9]{16}|(?:ya29|mfa|hv[sbr])\.[A-Za-z0-9_-]{16,})(?![\w-])'
    r'|(?<![\w-])dapi[0-9a-fA-F]{32}(?![\w-])'
    r'|(?<![\w-])pul-[0-9a-fA-F]{40}(?![\w-])'
    r'|(?<![\w-])sq[abpu]_[0-9a-f]{40}(?![\w-])'
    r'|(?<![\w-])glsa_[A-Za-z0-9]{32}_[0-9a-f]{8}(?![\w-])'
    r'|(?<![\w-])sb_secret_[A-Za-z0-9_-]{22}_[A-Za-z0-9_-]{8}(?![\w-])'
    r'|(?<![\w-])(?ai:PMAK-[0-9a-f]{24}-[0-9a-f]{34}|PMAT-[0-9a-z]{26})(?![\w-])'
    r'|(?<![\w-])(?i:age-(?:secret-key-1[a-z0-9]{20,}|plugin-[a-z0-9+._-]+-1[a-z0-9]{6,}))(?![\w-])',
)
COMPACT_CREDENTIAL = re.compile(
    r'(?<![\w-])(?P<header>[A-Za-z0-9_-]{8,16384})\.(?:[A-Za-z0-9_-]*\.){1,3}[A-Za-z0-9_-]*',
)

# Serialized credentials and configuration files.
_ESCAPED_JSON_SPACE = r'(?:\s|\\+[nrt])*'
JSON_FIELD = re.compile(
    rf'(?<!\\)(?P<escapes>\\*)"(?P<key>(?:[\w.\[\] -]|\\+u[0-9a-f]{{4}}){{1,160}})'
    rf'(?P=escapes)"{_ESCAPED_JSON_SPACE}:{_ESCAPED_JSON_SPACE}', re.I,
)
JSON_CODEPOINT = re.compile(r'\\+u([0-9a-fA-F]{4})')
JSON_UNICODE_QUOTE = re.compile(r'(?<!\\)(?P<escapes>\\+)u0022', re.I)
SERIALIZED_KEY_SPACE = re.compile(r'\s+')
JSON_QUOTE = re.compile(r'(?<!\\)\\*"')
JSON_STRUCTURE = re.compile(JSON_QUOTE.pattern + r'|[{}\[\]]')
JSON_OBJECT_HEAD = re.compile(r'\{\s*(?="(?:[^"\\\r\n]|\\[^\r\n])*"\s*:)')
ESCAPED_JSON_VALUE_END = re.compile(_ESCAPED_JSON_SPACE + r'(?=[,}\]]|\Z)')
JSON_PRIMITIVE = re.compile(r'(?:true|false|null|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)')
ODBC_CREDENTIAL = re.compile(
    r'\b(?:pwd|password)[ \t]*=[ \t]*(?:\{(?:\}\}|[^}])*(?:\}|\Z)'
    r'|(?=[^ \t"\'{\r\n])(?:' + _QUOTED_CREDENTIAL + r"""|\\[\s\S]|[^;\r\n'"\\])+)""", re.I,
)
_PGPASS_HOST = r"""(?:\\[^\r\n]|[^:\s`'"\\]){1,512}"""
_PGPASS_FIELD = r'(?:\\[^\r\n]|[^:\\\r\n])*'
PGPASS_RECORD = re.compile(
    r'(?<![\w/])' + _PGPASS_HOST + r':(?:[0-9]{1,5}|\*):'
    + _PGPASS_FIELD + ':' + _PGPASS_FIELD + r':[^\r\n]+',
)
_QUOTED_CONFIG_HEADER = rf'(?P<header>\b{_CREDENTIAL_FIELD}["\']?[ \t]*=[ \t]*)'
TRIPLE_QUOTED_CREDENTIAL = re.compile(
    _QUOTED_CONFIG_HEADER + r'(?P<fence>"""|\'\'\')'
    r'(?:\\(?:[\s\S]|\Z)|(?!(?P=fence))[^\\])*?(?:(?P=fence)|\Z)', re.I,
)
QUOTED_CONFIG_CREDENTIAL = re.compile(
    _QUOTED_CONFIG_HEADER + r'(?=["\'])' + _CREDENTIAL_VALUE, re.I,
)
_YAML_FIELD_KEY = r'''\w(?:[\w.\[\]-]|[^\S\r\n]){0,159}|'(?:''|[^'\r\n]){1,160}'|"(?:\\[^\r\n]|[^"\\\r\n]){1,160}"'''
_YAML_NODE_PROPERTY = r'!<[^>\r\n]+>|![^\s,\[\]{}]*|&[^\s,\[\]{}]+'
_YAML_BLANK_OR_COMMENT = r'[ \t]*(?:#[^\r\n]*)?(?:\r\n|[\r\n])'
CONFIG_PREFIX = re.compile(r'[ \t]*(?:-[ \t]+)?')
CONFIG_FIELD = re.compile(
    rf'''(?<![^\r\n]){CONFIG_PREFIX.pattern}(?P<explicit>\?(?=[ \t\r\n])(?:{_YAML_BLANK_OR_COMMENT})*[ \t]*)?'''
    rf'''(?:(?:{_YAML_NODE_PROPERTY})[ \t]+)*'''
    rf'''(?P<key>{_YAML_FIELD_KEY}|["']?(?:{_HEADER_CREDENTIALS}|{_CREDENTIAL_FIELD})["']?)'''
    rf'(?(explicit)(?:{_YAML_BLANK_OR_COMMENT})+(?P<explicit_indent>[ \t]*):|[ \t]*[:=])'
    r'[ \t]*(?P<value>[^\r\n]*)(?:\r\n|[\r\n]|$)', re.I,
)
_YAML_FLOW_TRIVIA = r'(?:[ \t\r\n]|#[^\r\n]*(?:\r\n|[\r\n]|\Z))*'
_YAML_FLOW_PROPERTIES = rf'(?:(?:{_YAML_NODE_PROPERTY})(?=[ \t\r\n]){_YAML_FLOW_TRIVIA})*'
YAML_FLOW_FIELD = re.compile(
    rf'''(?:(?P<flow>(?<=[{{,\[]){_YAML_FLOW_TRIVIA})|(?<![^\r\n])[ \t]*(?:-[ \t]+)?)'''
    rf'''(?:\?(?=[ \t\r\n]){_YAML_FLOW_TRIVIA})?{_YAML_FLOW_PROPERTIES}(?P<key>{_YAML_FIELD_KEY})'''
    rf'''{_YAML_FLOW_TRIVIA}:{_YAML_FLOW_TRIVIA}{_YAML_FLOW_PROPERTIES}'''
    rf'''(?:(?P<collection>[\[{{])|(?(flow)(?=[^,\]}}\s]|$)|(?!)))''',
)
YAML_FLOW_COLLECTION_END = re.compile(r'[ \t]*(?=[,}\]\r\n]|[ \t]+#|\Z)')
YAML_FLOW_SCALAR_END = re.compile(rf'{_YAML_FLOW_TRIVIA}(?=[,}}\]]|\Z)')
YAML_FLOW_VALUE_RANGE = re.compile(
    rf'''(?P<comment>(?<!\S)#[^\r\n]*)|(?:\A|(?<=[{{\[,:])){_YAML_FLOW_TRIVIA}{_YAML_FLOW_PROPERTIES}'''
    r'''(?P<quoted>"(?:\\[\s\S]|[^"\\])*"|'(?:''|[^'])*')''',
)
YAML_FLOW_STRUCTURE = re.compile(YAML_FLOW_VALUE_RANGE.pattern + r'|(?P<bracket>[\[\]{}])')
YAML_FENCE = re.compile(
    r'^[ \t]*(?P<fence>\x60{3,}|~{3,})[ \t]*ya?ml(?:[ \t]+[^\r\n]*)?\r?\n'
    r'(?P<body>[\s\S]*?)(?:^[ \t]*(?P=fence)[\x60~]*[ \t]*(?:\r?\n|\Z)|\Z)', re.I | re.M,
)
YAML_ANCHOR_LINE = re.compile(
    r'''(?<![^\r\n])[ \t]*(?:[\[{]|(?:(?:[-?][ \t]+)?(?:[\w.-]+|"[^"\r\n]+"|'[^'\r\n]+')[ \t]*:[ \t]*'''
    r'|-[ \t]+)(?:![^\s]+[ \t]+)*(?:&[\w-]+|[\[{]))',
)
YAML_ANCHOR = re.compile(r'(?<![\w-])&[\w-]+')
YAML_ALIAS = re.compile(r'(?<![\w-])\*[\w-]+')
YAML_ESCAPED_ANCHOR = re.compile(r'\\(?:x26|u0026|U00000026)|&(?=\\[xuU])')
YAML_ESCAPED_ALIAS = re.compile(r'\\(?:x2[aA]|u002[aA]|U0000002[aA])|\*(?=\\[xuU])')
YAML_JSON_CONTROL = re.compile(r'[\x7f-\x9f\u2028\u2029\ud800-\udfff\ufffe\uffff]')
_TOML_KEY_PART = r'''(?:[A-Za-z0-9_-]+|"(?:\\[^\r\n]|[^"\\\r\n])*"|'[^'\r\n]*')'''
_TOML_KEY = rf'{_TOML_KEY_PART}(?:[ \t]*\.[ \t]*{_TOML_KEY_PART})*'
TOML_KEY_PART = re.compile(_TOML_KEY_PART)
TOML_FIELD = re.compile(
    rf'(?:(?<=[{{,])[ \t\r\n]*|(?<![^\r\n])[ \t]*)(?P<key>{_TOML_KEY})[ \t]*=[ \t]*',
)
TOML_SECTION = re.compile(
    rf'(?<![^\r\n])[ \t]*(?:(?P<array>\[)?\[[ \t]*(?P<key>{_TOML_KEY})[ \t]*\](?(array)\])'
    r'(?=[ \t]*(?:#|\r\n|[\r\n]|\Z))|(?:\x60{3,}|~{3,})[^\r\n]*)',
)
_TOML_STRING = (
    r'''(?:"{3}(?:\\(?:[\s\S]|\Z)|"(?!"{2})|[^"\\])*(?:"{3,5}|\Z)|'{3}[\s\S]*?(?:'{3,5}|\Z)'''
    r'''|"(?:\\[^\r\n]|[^"\\\r\n])*(?:"|(?=[\r\n]|\Z))|'[^'\r\n]*(?:'|(?=[\r\n]|\Z)))'''
)
TOML_STRING = re.compile(
    r'''(?:"{3}(?:\\[\s\S]|"(?!"{2})|[^"\\])*"{3,5}|'{3}[\s\S]*?'{3,5}'''
    r'''|"(?:\\[^\r\n]|[^"\\\r\n])*"|'[^'\r\n]*')''',
)
TOML_STRUCTURE = re.compile(rf'(?P<string>{_TOML_STRING})|(?P<comment>#[^\r\n]*)|(?P<bracket>[\[\]{{}}])')
TOML_VALUE_END = re.compile(r'[ \t]*(?=[,}\]#\r\n]|\Z)')
_TOML_DIGITS = r'[0-9](?:_?[0-9])*'
_TOML_TIME = r'\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?'
TOML_BARE_VALUE = re.compile(
    rf'(?:\d{{4}}-\d{{2}}-\d{{2}}(?:[Tt ]{_TOML_TIME}(?:[Zz]|[+-]\d{{2}}:\d{{2}})?)?|{_TOML_TIME}'
    r'|true|false|[+-]?(?:inf|nan)|0x[0-9a-fA-F](?:_?[0-9a-fA-F])*|0o[0-7](?:_?[0-7])*|0b[01](?:_?[01])*'
    rf'|[+-]?{_TOML_DIGITS}(?:\.{_TOML_DIGITS})?(?:[eE][+-]?{_TOML_DIGITS})?)',
)
CONFIG_LINE = re.compile(r'[^\r\n]*(?:\r\n|[\r\n]|$)')
YAML_QUOTED_VALUE_END = re.compile(r'(?:[ \t]+#[^\r\n]*|[ \t]*)(?=[\r\n]|\Z)')
YAML_SINGLE_QUOTED_VALUE = re.compile(r"'(?:''|[^'])*'" + YAML_QUOTED_VALUE_END.pattern)
YAML_BLOCK_VALUE = re.compile(r'[|>](?:[1-9][+-]?|[+-][1-9]?)?(?:[ \t]+#.*)?[ \t]*\Z')
YAML_SCALAR_HEADER = re.compile(
    r'''(?<![^\r\n])[ \t]*(?:-[ \t]+)?(?P<key>[\w.\[\] -]+|"[^"\r\n]+"|'[^'\r\n]+')'''
    r"""[ \t]*:[ \t]*(?P<value>['|>][^\r\n]*)(?:\r\n|[\r\n]|\Z)""",
)
XML_CREDENTIAL = re.compile(
    rf'<(?P<tag>(?:[\w.-]+:)?(?:{_HEADER_CREDENTIALS}|{_CREDENTIAL_FIELD}'
    r'|auth-user-pass|http-proxy-user-pass|pkcs12|tls-(?:auth|crypt(?:-v2)?)))(?=[\s>])'
    r'''(?:[^>"']|"[^"]*"|'[^']*')*(?<!/)>[\s\S]*?(?:</(?P=tag)\s*>|$)''', re.I,
)
NETRC_HINT = re.compile(r'(?<!\w)\.netrc\b|\bmachine[ \t]+\S+|\bdefault\s+(?:login|account|password)\b', re.I)
# The unquoted netrc token ends at whitespace, including when it contains punctuation.
_NETRC_VALUE = r'(?:"(?:\\[\s\S]|[^"\\])*(?:"|$)|(?:\\(?:[\s\S]|$)|[^ \t\r\n\\])+)'
_NETRC_KEY = r'password(?!\s*[:=][ \t\r\n])'
NETRC_PASSWORD = re.compile(r'(?<![\w-])' + _NETRC_KEY + r'[ \t\r\n]+' + _NETRC_VALUE, re.I)
NETRC_PASSWORD_LINE = re.compile(r'(?<![^\r\n])[ \t]*' + _NETRC_KEY + r'[ \t]+' + _NETRC_VALUE, re.I)

# Signed URL queries.
# Signed queries use ASCII URL characters. Leave surrounding Unicode prose outside the match.
_QUERY_PAIR = r"[a-z][a-z0-9_-]*=[a-z0-9._~%:/@=+!$?*()',;-]*"
QUERY_CLUSTER = re.compile(
    rf'(?<![\w-])\??(?:{_QUERY_PAIR}&(?:amp;|#(?:0*38|x0*26);)?)+{_QUERY_PAIR}', re.I | re.ASCII,
)
SAS_VERSION = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}(?=$|[^a-zA-Z0-9_-])')

# Shell and CLI syntax.
CURL_COMMAND = re.compile(r'\bcurl\b')
CURL_SECRET = re.compile(r'(?<!\S)-[buU][ \t]*' + _CREDENTIAL_VALUE)
_SHELL_WORD = r'(?:' + _QUOTED_CREDENTIAL + r'''|\\[\s\S]|[^\s;|&<>()"'\\\x60])+'''
SHELL_ARGUMENT = re.compile(r'[ \t]*(?P<word>' + _SHELL_WORD + ')')
SHELL_REDIRECT = re.compile(r'[ \t]*(?:[0-9]+)?(?P<operator><<<|<<-?|[<>]&|<>|&>>?|>>|>\||[<>])')
_REDIS_COMMAND = r'''(?P<redis>\b(?:redis|valkey)-cli(?:\.exe)?["']?(?=[ \t<>;\r\n)|&]|\Z))'''
_REGISTRY_COMMAND = r'''(?P<registry>\b(?:docker|podman(?:-remote)?)(?:\.exe)?["']?(?=[ \t<>]|&>))'''
_SQLCMD_PASSWORD_ENV = r'(?i:SQLCMDPASSWORD|OSQLPASSWORD)'
STDIN_CREDENTIAL_COMMAND = re.compile(_REDIS_COMMAND + '|' + _REGISTRY_COMMAND)
CREDENTIAL_COMMAND = re.compile(
    r'''(?P<sshpass>\bsshpass["']?(?=[ \t]))|(?P<aws>\baws(?:\.exe)?["']?(?=[ \t]))'''
    r'''|(?P<mysql>\b(?:mysql(?:admin|binlog|check|dump|import|pump|sh|show|slap)?'''
    r'''|mariadb(?:-admin|-binlog|-check|-dump|-import|-show|-slap)?)(?:\.exe)?["']?(?=[ \t<>]|&>))'''
    r'''|(?P<sqlcmd>(?<![\w-])(?i:sqlcmd(?:\.exe)?)["']?(?=[ \t<>]|&>))'''
    r'''|''' + _REDIS_COMMAND + '|' + _REGISTRY_COMMAND
    + r'''|(?<![\w-])(?P<env_quote>["']?)(?:SSHPASS|REDISCLI_AUTH|VALKEYCLI_AUTH)[ \t]*=''',
)
SQLCMD_CONTINUATION = re.compile(r'(?<![\x60^])(?:\^\^|\x60\x60)*(?P<continuation>[\x60^]\r?\n)')
SQLCMD_SHELL_ESCAPE = re.compile(r"""[\x60^](?P<character>[\x60^ \t&|<>()"'\\;-])""")
SQLCMD_LITERAL_ARGUMENT = re.compile(
    r'[ \t]*(?P<word>(?:"(?:\\[^\r\n]|[^"\\\r\n])*(?:"|(?=[\r\n]|\Z))|[^ \t\r\n"|])+)',
)
SQLCMD_SET_PASSWORD = re.compile(
    rf'(?<![\w-])(?i:set)[ \t]+(?:"{_SQLCMD_PASSWORD_ENV}=[^"\r\n]*(?:"|(?=[\r\n]|\Z))'
    rf'|{_SQLCMD_PASSWORD_ENV}=(?:\^(?:\r?\n|[^\r\n])|"[^"\r\n]*(?:"|(?=[\r\n]|\Z))|[^&|<>\r\n^"])*)',
)
SQLCMD_SET_START = re.compile(rf'(?<![\w-])(?i:set)[ \t]+"?{_SQLCMD_PASSWORD_ENV}=')
SQLCMD_SET_PREFIX = re.compile(r'@?[ \t]*(?:if[ \t][^\r\n]+|cmd(?:\.exe)?[ \t]+/[ck][ \t]*)?', re.I)
_SQLCMD_ENV_ASSIGNMENT = rf'(?<![\w-]){_SQLCMD_PASSWORD_ENV}[ \t]*=[ \t]*'
SQLCMD_ENV_ASSIGNMENT = re.compile(_SQLCMD_ENV_ASSIGNMENT)
SQLCMD_ENV_PASSWORD = re.compile(
    _SQLCMD_ENV_ASSIGNMENT +
    r"""(?:"(?:\\[^\r\n]|[^"\\\r\n])*(?:"|(?=[\r\n]|\Z))|'[^'\r\n]*(?:'|(?=[\r\n]|\Z))|[^\s"';&|<>]+)""",
)
AWS_CONFIGURATION_HINT = re.compile(
    r'''\b(?:configure|aws_(?:access_key_id|secret_access_key|session_token))\b["']?''', re.I,
)
MYSQL_LONG_PASSWORD = re.compile(r'--password[123]?=')
MYSQL_PASSWORD_HINT = re.compile(r'''(?<!\S)["']?(?P<flag>-[A-Za-z]*?p|--password[123]?=)(?=[^\s;|&])''')
REGISTRY_COMPUTED_LOGIN = re.compile(r'\blogin\b')
SHELL_COMMAND_TOKEN = re.compile(
    _QUOTED_CREDENTIAL + r'''|`(?:\\[\s\S]|[^`\\])*(?:`|\Z)|\\[\s\S]'''
    r'''|(?<!\S)#[^\r\n]*|&>>?|[<>]&|>\||\$\{|[(){}|&;\r\n]''',
)
REDIS_DOUBLE_QUOTED = re.compile(r'"((?:\\[\s\S]|[^"\\])*)"')
REDIS_KEYWORD_ESCAPE = re.compile(r'\\(?:x([0-9a-fA-F]{2})|(.))')
REDIS_INPUT_LINE = re.compile(r'^[^\n]*?(?=\r?\n|\Z)', re.M)
REDIS_REPEAT = re.compile(r'[ \t\r\n\f\v]*[+-]?[0-9]+\Z')
REDIS_INPUT_ARGUMENT = re.compile(
    r'''[ \t\r\f\v]*(?P<word>(?:"(?:\\[\s\S]|[^"\\])*(?:"|\Z)|'(?:\\'|[^'])*(?:'|\Z)|[^\s"'])+)''',
)
SHELL_HEADER_OPERATOR = re.compile(r'[ \t]*[;|&<>()]+')
SHELL_LIST_OPERATOR = re.compile(r'[ \t]*(?:\|&|\|\||[;&|])')
SHELL_PIPE_CONTINUATION = re.compile(r'(?<!\|)\|&?[ \t]*(?:#[^\r\n]*)?\r?\n(?:[ \t]*(?:#[^\r\n]*)?\r?\n)*\Z')
SHELL_VARIABLE = re.compile(r'\$(?:[a-zA-Z_]|[\d@*#?$!-]|\{)')
SHELL_EXPANSION = re.compile(r'[$<>]\(|\$\{(?![A-Za-z_][A-Za-z0-9_]*\})|\x60')
SHELL_CONTINUATION = re.compile(r'\\\r?\n')
HEREDOC_CONTINUATION = re.compile(r'(?<!\\)(?:\\\\)*(?P<continuation>\\\r?\n)')
HEREDOC_LITERAL_ESCAPE = re.compile(r'(?P<escape>\\)[\\$`]')
CREDENTIAL_HEREDOC = re.compile(
    rf'\b{_CREDENTIAL_FIELD}["\']?[ \t]*[:=][ \t]*<<(?P<stripped>-)?[ \t]*'
    r'(?P<quote>["\']?)(?P<delimiter>[A-Za-z_][\w.-]*)(?P=quote)[ \t]*(?:#[^\r\n]*)?(?:\r\n|[\r\n])'
    r'[\s\S]*?(?:(?<![^\r\n])(?(stripped)[ \t]*)(?-i:(?P=delimiter))(?=[\r\n]|\Z)|\Z)', re.I,
)
SHELL_CREDENTIAL_SUBSTITUTION = re.compile(
    rf'\b{_CREDENTIAL_FIELD}["\']?[ \t]*[:=][ \t]*["\']?(?:[$<>]\(|\x60)[\s\S]*\Z', re.I,
)

# Holdout text normalization.
HOLDOUT_NONWORD = re.compile(r'\W+')


def heredoc_end_pattern(delimiter, *, strip_tabs):
    """Match the closing line for a literal shell heredoc delimiter."""
    tabs = r'\t*' if strip_tabs else ''
    return re.compile(rf'^{tabs}{re.escape(delimiter)}\r?$', re.M)
