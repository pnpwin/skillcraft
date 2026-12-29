import base64
import json
import sqlite3
import sys
import unittest
from contextlib import closing
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import REPO as ROOT
from scripts.learning import SCHEMA as JOURNAL_SCHEMA, main
from scripts.learning_after_turn import enqueue_observations
from scripts.learning_history import (_check_session_scope, _excerpt, _scope, history_observations, import_history,
                                      _store_observations, require_current_archive_consent)
from scripts.learning_observations import SCHEMA as OBSERVATION_SCHEMA
from scripts.learning_observations import save_feedback
from scripts.learning_reflection import _evidence, _without_excluded, _without_holdout, basic_evidence
from scripts.learning_reflection import ReviewConflict, SCHEMA as REFLECTION_SCHEMA


def session(*turns):
    return {'session': 'session-1', 'turns': [
        {'id': turn_id, 'user': user, 'assistant': answer}
        for turn_id, user, answer in turns
    ]}


def evidence_row(observation):
    return {'id': 42, 'kind': 'correction', 'skill': None, 'version': None,
            'excerpt': observation['excerpt'], 'details': json.dumps(observation['details'])}


class LearningHistoryTests(unittest.TestCase):
    def test_cli_warns_before_saving_or_running_an_archive_import(self):
        for mode in ([], ['--run'], ['--preview']):
            with self.subTest(mode=mode):
                stdout, stderr = StringIO(), StringIO()
                preview = mode == ['--preview']

                def import_history(*args, **kwargs):
                    self.assertEqual(kwargs['preview'], preview)
                    self.assertEqual(kwargs['run'], mode == ['--run'])
                    if preview:
                        self.assertEqual(stderr.getvalue(), '')
                    else:
                        self.assertIn('passwords, API keys', stderr.getvalue())
                        self.assertIn('configured LLM provider', stderr.getvalue())
                    return {'preview': preview}

                with (redirect_stdout(stdout), redirect_stderr(stderr),
                      patch('scripts.learning_history.import_history', side_effect=import_history) as imported):
                    status = main(['import-history', str(ROOT), '--session', 'fixture-session', *mode])
                self.assertEqual(status, 0)
                imported.assert_called_once()
                self.assertEqual(json.loads(stdout.getvalue()), {'preview': preview})

    def test_import_reads_history_with_the_approved_runner_snapshot(self):
        root = Path('/home/owner/project')
        settings = {'binary': '/opt/bin/codex'}
        config = {'root': root, 'state': root / 'state', 'automation': {'harnesses': {'codex': settings}}}

        @contextmanager
        def approved(instance, harness, supplied):
            self.assertEqual((instance, harness, supplied), (config, 'codex', settings))
            with patch.dict('os.environ', {'SKILLCRAFT_CODEX': '/tmp/approved/codex'}):
                yield

        with (patch('scripts.learning_history._scope', return_value=config),
              patch('scripts.learning_worker.approved_runner', approved),
              patch('scripts.codex_history.read_codex_history', return_value=[]) as read):
            import_history(root, ['thread-1'], preview=True)
        self.assertEqual(read.call_args.args[2]['binary'], '/tmp/approved/codex')

    def test_import_needs_codex_enrollment(self):
        config = {'root': ROOT, 'sources': ['sessions'], 'automation_needs_approval': False,
                  'automation': {'reflect': True, 'harnesses': {'hermes': {'model': 'example'}}}}
        with patch('scripts.learning_history.config_for', return_value=config):
            with self.assertRaisesRegex(ValueError, 'enrolled Codex harness'):
                _scope(ROOT)

    def test_holdout_containment_uses_original_unredacted_fields(self):
        prompt = 'Inspect the sample from https://example.invalid/fixture and report independent results.'
        holdout = ({'id': 'case-1', 'prompt': prompt},)
        turns = [('quoted', 'Compare these two reports.', f'The original request was: {prompt}')]
        rows, inspected = history_observations([session(*turns)], ['quoted'], holdout=holdout)
        self.assertEqual((rows, inspected), ([], 1))

    def test_equivalent_json_text_masks_only_the_private_span(self):
        for value, spelling in (('fixture@example.invalid', r'fixture\u0040example.invalid'),
                                ('https://example.invalid/file', r'https\u003a\/\/example.invalid\/file')):
            with self.subTest(value=value):
                literal = json.dumps({'notes': [{'text': '資料 ' + value + ' итоги'}], 'count': 3}, ensure_ascii=False)
                alternate = literal.replace(value, spelling)
                self.assertEqual(json.loads(literal), json.loads(alternate))
                expected = literal.replace(value, '[redacted]')
                for text in (literal, alternate):
                    self.assertEqual(_excerpt('До ' + text + ' после'), 'До ' + expected + ' после')
                    self.assertEqual(_excerpt(text[:-3]), expected[:-3])
                    self.assertEqual(_excerpt(text.split(' итоги')[0]), expected.split(' итоги')[0])

    def test_json_text_keeps_ordinary_spelling_and_clips_after_masking(self):
        ordinary = json.dumps({'note': 'Заказы 📊 東京', 'count': 12})
        self.assertEqual(_excerpt(ordinary), ordinary)
        original = ordinary + r' {"note": "fixture\u0040example.invalid", "count": 3}'
        safe = ordinary + ' {"note": "[redacted]", "count": 3}'
        self.assertEqual(_excerpt(original, limit=None), safe)
        self.assertEqual(_excerpt(original, limit=len(ordinary) + 17), safe[:len(ordinary) + 17])
        for limit in (700, 4000):
            prefix = 'a' * (limit - len(ordinary) - 16)
            self.assertEqual(_excerpt(prefix + original, limit=limit), (prefix + safe)[:limit])

    def test_json_text_preserves_unrelated_strings_and_repeated_fields(self):
        body = r'{"field":"\u0414\u0430", "field":"fixture\u0040example.invalid", "field":"資料"}'
        expected = r'{"field":"\u0414\u0430", "field":"[redacted]", "field":"資料"}'
        self.assertEqual(_excerpt(body), expected)
        self.assertEqual(_excerpt(expected), expected)

    def test_history_checks_decoded_holdout_before_masking(self):
        for prompt in ('Сверь два отчёта по проектам', 'Compare 𠮷 in two reports', 'Compare two\nproject reports'):
            with self.subTest(prompt=prompt):
                holdout = ({'id': 'case-1', 'prompt': prompt},)
                text = 'Report. ' * 100 + json.dumps({'note': prompt})
                rows, inspected = history_observations([session(('quoted', 'Compare them.', text))], ['quoted'],
                                                       holdout=holdout)
                self.assertEqual((rows, inspected), ([], 1))

    def test_import_needs_full_json_check_when_an_old_preview_is_insufficient(self):
        case = {'id': 'case-1', 'prompt': 'Inspect the archived worksheet.'}
        source = [session(('user', 'Compare these two reports.', 'Notes. ' * 120))]
        checked, _ = history_observations(source, ['user'], holdout=[case])
        old = sha256(json.dumps([case['id'], case['prompt'], []]).encode()).hexdigest()
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript(JOURNAL_SCHEMA)
            db.executescript(OBSERVATION_SCHEMA)
            item, = checked
            _store_observations(db, [{**item, 'details': {**item['details'], 'history_holdout': [old]}}])
            saved = db.execute('SELECT * FROM observations').fetchall()
            self.assertEqual(_without_holdout(db, saved, [case]), [])
            self.assertEqual(_without_holdout(db, saved, []), saved)
            _store_observations(db, checked)
            refreshed = db.execute('SELECT * FROM observations').fetchall()
            self.assertEqual(_without_holdout(db, refreshed, [case]), refreshed)
            self.assertEqual([r['id'] for r in refreshed], [saved[0]['id']])

    def test_saved_import_is_filtered_again_without_changing_the_source(self):
        original = r'{"note": "fixture\u0040example.invalid", "total": 12}'
        row = evidence_row({'excerpt': original, 'details': dict(
            prompt=original, answer=original, history_import=True, historical_context=True, review_turn='turn')})
        before = dict(row)
        evidence = _evidence(row)
        self.assertEqual(row, before)
        for field in ('request', 'answer', 'feedback'):
            self.assertEqual(evidence[field], '{"note": "[redacted]", "total": 12}')

    def test_reimport_refreshes_changed_mask_only_for_exact_full_source(self):
        body = r'{"note": "fixture\u0040example.invalid", "total": 12}'
        case = {'id': 'case-1', 'prompt': 'Inspect the archived worksheet.'}
        source = [{**session(('user', body, body)), 'history_profile': 'fixture'}]
        checked, _ = history_observations(source, ['user'], holdout=[case])
        item, = checked
        old = {**item, 'excerpt': body, 'details': {
            **item['details'], 'prompt': body, 'answer': body, 'history_holdout': []}}
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript(JOURNAL_SCHEMA)
            db.executescript(OBSERVATION_SCHEMA)
            _store_observations(db, [old])
            before, = db.execute('SELECT * FROM observations')
            self.assertEqual(_without_holdout(db, [before], [case]), [])
            other = [{**session(('user', body, body + ' ')), 'history_profile': 'fixture'}]
            changed, _ = history_observations(other, ['user'], holdout=[case])
            _store_observations(db, changed)
            self.assertEqual(db.execute('SELECT * FROM observations').fetchall(), [before])
            _store_observations(db, checked)
            after, = db.execute('SELECT * FROM observations')
            self.assertEqual(_without_holdout(db, [after], [case]), [after])
            for key in ('id', 'witness', 'excerpt'):
                self.assertEqual(before[key], after[key])
            self.assertEqual(json.loads(after['details']), {
                **json.loads(before['details']), 'history_holdout': item['details']['history_holdout']})
            self.assertEqual(_evidence(after)['answer'], item['details']['answer'])

    def test_saved_teaching_that_needs_masking_is_only_context(self):
        original = (r'Remember this rule: For future sessions, always show the count before the note '
                    r'{"note": "fixture\u0040example.invalid"}')
        row = evidence_row({'excerpt': original, 'details': dict(
            prompt=original, answer='', history_import=True, review_turn='turn')})
        evidence = _evidence(row)
        self.assertEqual(evidence['kind'], 'historical_context')
        self.assertIn('[redacted]', evidence['request'])
        self.assertNotIn('example.invalid', evidence['feedback'])

    def test_saved_rule_authority_is_independent_of_preview_formatting(self):
        start = 'Remember this rule: For future sessions, always show the count before the note'
        for suffix in ('  ', ' and field' + ' names' * 120):
            original = start + suffix
            row = evidence_row({'excerpt': original, 'details': dict(
                prompt=original, answer='', history_import=True, review_turn='turn')})
            evidence = _evidence(row)
            self.assertEqual(evidence['kind'], 'user_rule')
            self.assertLessEqual(len(evidence['request']), 700)

    def test_imported_history_covers_candidate_holdout_subset_without_group_identity(self):
        holdout = ({'id': 'case-1', 'prompt': 'Inspect the archived worksheet.'},
                   {'id': 'case-2', 'prompt': 'Count the reports in the last operating period.'})
        rule = 'Remember this rule: For future sessions, always preserve the owner label in meeting action lists.'
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript(JOURNAL_SCHEMA)
            db.executescript(OBSERVATION_SCHEMA)
            rows, _ = history_observations([session(('teaching', rule, 'Understood.'))], holdout=holdout)
            _store_observations(db, rows)
            saved = db.execute('SELECT * FROM observations').fetchall()
            self.assertEqual(len(saved), 1)
            case = {**holdout[0], 'group': holdout[0]['id']}
            self.assertEqual(_without_holdout(db, saved, [case]), saved)
            new_negative = {**case, 'trigger_negatives': ['Write a sample case instead.']}
            self.assertEqual(_without_holdout(db, saved, [new_negative]), [])

    def test_rejects_unproven_or_excluded_historical_skill_use(self):
        data = [session(('prior', 'Check this report.', 'Reviewed.'),
                        ('next', 'Update the report for the latest figures.', 'Updated.'))]
        data[0]['history_profile'] = 'selected'
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript(JOURNAL_SCHEMA)
            insert = "INSERT INTO messages(harness,session,turn,role,bindings) VALUES('codex','session-1',?,'assistant',?)"
            db.execute(insert, ('prior', json.dumps({'allowed': 'old-hash'})))
            db.execute("INSERT INTO history_message_profiles VALUES(last_insert_rowid(), 'selected')")
            excluded = {'opted-out'}
            self.assertEqual(history_observations(data, ['next'], excluded=excluded, db=db)[0], [])
            db.execute(insert, ('next', json.dumps({'opted-out': 'old-hash'})))
            db.execute("INSERT INTO history_message_profiles VALUES(last_insert_rowid(), 'selected')")
            self.assertEqual(history_observations(data, ['next'], excluded=excluded, db=db)[0], [])
            db.execute("UPDATE messages SET bindings=? WHERE turn='next'", (json.dumps({'other': 'old-hash'}),))
            rows, _ = history_observations(data, ['next'], excluded=excluded, db=db)
            self.assertEqual(rows[0]['details']['history_bindings'], ['allowed', 'other'])

    def test_historical_excerpt_removes_credential_formats_from_both_speakers(self):
        pem = b'-----BEGIN PRIVATE KEY-----\n' + b'private-material-fixture-' * 6 + b'\n-----END PRIVATE KEY-----'
        encoded_pem = base64.b64encode(pem).decode()
        wrapped_pems = [tuple(encoded_pem[i:i + width] for i in range(0, len(encoded_pem), width))
                        for width in (64, 76)]
        age_body = ('QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L' * 2)[:58]
        service_token = 'ops_eyJ' + 'Q2ZXY5Kw' * 75 + 'SERVICE_ACCOUNT_END'
        jose_header = base64.urlsafe_b64encode(b'{\n  "alg": "HS256", "typ": "JWT"\n}').decode().rstrip('=')
        discord_header = base64.urlsafe_b64encode(b'123456789012345678').decode().rstrip('=')
        databricks_pat = 'dapi' + bytes(range(16)).hex().upper()
        pulumi_pat = 'pul-' + bytes(range(20)).hex()
        new_relic_key = 'NRAK-' + bytes(range(32, 48)).hex().upper()
        escaped_secret = json.dumps({'client_secret': 'ESCAPED_JSON_FIXTURE"ESCAPED_JSON_SUFFIX',
                                    'visible': 'Keep this metadata.'}, indent=2)
        escaped_json = json.dumps(escaped_secret)[1:-1]
        unicode_key = escaped_secret.replace('client_secret', r'client\u005fsecret')
        escaped_json_key = json.dumps(unicode_key)[1:-1]
        aws_secret = 'AWS_FIXTURE_' + 'AbC9+/' * 4 + 'End0'
        fixtures = (
            ('-----BEGIN PRIVATE KEY-----\nPRIVATE_FIXTURE\n-----END PRIVATE KEY-----', ('PRIVATE_FIXTURE',)),
            ('PRIVATE_KEY=-----BEGIN PRIVATE KEY-----\nASSIGNED_PEM_FIXTURE\n-----END PRIVATE KEY-----',
             ('ASSIGNED_PEM_FIXTURE',)),
            ('-----BEGIN PGP PRIVATE KEY BLOCK-----\n\nPGP_PRIVATE_FIXTURE\n-----END PRIVATE KEY-----\n'
             'PGP_AFTER_WRONG_FOOTER_FIXTURE\n-----END PGP PRIVATE KEY BLOCK-----',
             ('PGP_PRIVATE_FIXTURE', 'PGP_AFTER_WRONG_FOOTER_FIXTURE')),
            ('-----BEGIN PGP PRIVATE KEY BLOCK-----\n\nPGP_TRUNCATED_FIXTURE', ('PGP_TRUNCATED_FIXTURE',)),
            ('PuTTY-User-Key-File-3: ssh-ed25519\nEncryption: none\nPrivate-Lines: 1\n'
             'PUTTY_PRIVATE_FIXTURE\nPrivate-MAC: PUTTY_MAC_FIXTURE', ('PUTTY_PRIVATE_FIXTURE', 'PUTTY_MAC_FIXTURE')),
            ('-----BEGIN OpenVPN Static key V1-----\n' + '01' * 256 + '\n-----END OpenVPN Static key V1-----',
             ('01' * 16,)),
            ('-----BEGIN OpenVPN tls-crypt-v2 client key-----\nVPN_CLIENT_FIXTURE\n'
             '-----END OpenVPN tls-crypt-v2 client key-----', ('VPN_CLIENT_FIXTURE',)),
            ('<auth-user-pass>\nowner\nVPN_INLINE_FIXTURE\n</auth-user-pass>', ('VPN_INLINE_FIXTURE',)),
            ('<http-proxy-user-pass>\nowner\nVPN_PROXY_PASSWORD_FIXTURE\n</http-proxy-user-pass>',
             ('VPN_PROXY_PASSWORD_FIXTURE',)),
            ('<pkcs12>\nVPN_PKCS12_FIXTURE\n</pkcs12>', ('VPN_PKCS12_FIXTURE',)),
            ('PresharedKey = WIREGUARD_PRESHARED_FIXTURE', ('WIREGUARD_PRESHARED_FIXTURE',)),
            ('Authorization: Basic B64_FIXTURE', ('B64_FIXTURE',)),
            ('Set-Cookie: SID=COOKIE_FIXTURE', ('COOKIE_FIXTURE',)),
            ('AWS_SECRET_ACCESS_KEY=ACCESS_FIXTURE', ('ACCESS_FIXTURE',)),
            ('AWS_SESSION_TOKEN=SESSION_FIXTURE', ('SESSION_FIXTURE',)),
            ('PGPASSWORD=DATABASE_FIXTURE', ('DATABASE_FIXTURE',)),
            ('curl --cookie "sid=CLI COOKIE FIXTURE" https://example.invalid/', ('CLI COOKIE FIXTURE',)),
            (r"PGPASSWORD='first'\''CONCATENATED_TAIL'", ('CONCATENATED_TAIL',)),
            ("curl -b 'sid=SHORT_COOKIE_FIXTURE' -u 'account:XAUTH_FIXTURE'", ('SHORT_COOKIE_FIXTURE', 'XAUTH_FIXTURE')),
            ("curl -u 'account:REVERSE_AUTH_FIXTURE' \\\n -b 'sid=REVERSE_COOKIE_FIXTURE'",
             ('REVERSE_AUTH_FIXTURE', 'REVERSE_COOKIE_FIXTURE')),
            ("curl --user \\\n  'account:LONG_CONTINUATION_FIXTURE'", ('LONG_CONTINUATION_FIXTURE',)),
            ('psql postgres://owner:\\\nURL_PASSWORD_FIXTURE@localhost/demo', ('URL_PASSWORD_FIXTURE',)),
            ('localhost:5432:database:owner:PGPASS_PASSWORD_FIXTURE', ('PGPASS_PASSWORD_FIXTURE',)),
            (r'\:\:1:5432:database\:test:owner:leading\:PGPASS_ESCAPED_FIXTURE', ('PGPASS_ESCAPED_FIXTURE',)),
            ('The .pgpass entry is `*:*:database:owner:PGPASS_WILDCARD_FIXTURE with whitespace`',
             ('PGPASS_WILDCARD_FIXTURE',)),
            ('\"client_secret\": \"CLIENT \\\"QUOTED\\\" FIXTURE\"', ('QUOTED',)),
            ('{\"client_secret\":\n \"JSON_CLIENT_SECRET_FIXTURE\"}', ('JSON_CLIENT_SECRET_FIXTURE',)),
            ('{\"AWS_SECRET_ACCESS_KEY\":\n \"JSON_ACCESS_KEY_FIXTURE\"}', ('JSON_ACCESS_KEY_FIXTURE',)),
            ('{\"dbPassword\": \"CAMEL_PASSWORD_FIXTURE\", \"awsSecretAccessKey\": \"CAMEL_ACCESS_KEY_FIXTURE\"}',
             ('CAMEL_PASSWORD_FIXTURE', 'CAMEL_ACCESS_KEY_FIXTURE')),
            ('settings:\n  primaryDbPassword: |\n    PREFIXED_YAML_PASSWORD_FIXTURE', ('PREFIXED_YAML_PASSWORD_FIXTURE',)),
            ('spring.security.oauth2.client.registration.work.client-secret: |\n  DOTTED_YAML_SECRET_FIXTURE',
             ('DOTTED_YAML_SECRET_FIXTURE',)),
            ('spring.security.oauth2.client.registration[work].client-secret = first DOTTED_INI_SECRET_FIXTURE',
             ('DOTTED_INI_SECRET_FIXTURE',)),
            ('{\"Cookie\":\n \"sid=JSON_COOKIE_FIXTURE\"}', ('JSON_COOKIE_FIXTURE',)),
            ('{\"Authorization\":\n \"Basic JSON_AUTH_FIXTURE\"}', ('JSON_AUTH_FIXTURE',)),
            ('Proxy-Authorization: Basic\r\n FOLDED_AUTH_FIXTURE', ('FOLDED_AUTH_FIXTURE',)),
            ('//registry.npmjs.org/:_authToken=NPM_AUTH_TOKEN_FIXTURE', ('NPM_AUTH_TOKEN_FIXTURE',)),
            ('//registry.example.invalid/:_auth=NPM_AUTH_FIXTURE', ('NPM_AUTH_FIXTURE',)),
            ('{\"refreshToken\": \"REFRESH_TOKEN_FIXTURE\"}', ('REFRESH_TOKEN_FIXTURE',)),
            ('DefaultEndpointsProtocol=https;AccountName=example;AccountKey=ACCOUNT_KEY_FIXTURE==;EndpointSuffix=example.invalid',
             ('ACCOUNT_KEY_FIXTURE',)),
            ('AccountName=example;SharedAccessSignature=sv=fixture&sig=SHARED_SIGNATURE_FIXTURE;',
             ('SHARED_SIGNATURE_FIXTURE',)),
            ('?sv=2024-11-04&sp=r&sig=AZURE_SAS_SIGNATURE_FIXTURE%2F%3D', ('AZURE_SAS_SIGNATURE_FIXTURE',)),
            ('sig=AZURE_FIRST_SIGNATURE_FIXTURE%3D&amp;sv=2024-11-04&amp;sp=r', ('AZURE_FIRST_SIGNATURE_FIXTURE',)),
            ('?sv=2024-11-04&#38;sig=AZURE_ESCAPED_SEPARATOR_FIXTURE%3D', ('AZURE_ESCAPED_SEPARATOR_FIXTURE',)),
            ('Use ?sig=AZURE_PERIOD_FIXTURE%3D&sv=2024-11-04.', ('AZURE_PERIOD_FIXTURE',)),
            ('Use ?sig=AZURE_EXCLAMATION_FIXTURE%3D&sv=2024-11-04!', ('AZURE_EXCLAMATION_FIXTURE',)),
            ('See [?sig=AZURE_MARKDOWN_FIXTURE%3D&sv=2024-11-04].', ('AZURE_MARKDOWN_FIXTURE',)),
            ('Use ?sig=AZURE_FRAGMENT_FIXTURE%3D&sv=2024-11-04#section', ('AZURE_FRAGMENT_FIXTURE',)),
            ('«?sig=AZURE_GUILLEMET_FIXTURE%3D&sv=2024-11-04»', ('AZURE_GUILLEMET_FIXTURE',)),
            ('“?sig=AZURE_QUOTE_FIXTURE%3D&sv=2024-11-04”', ('AZURE_QUOTE_FIXTURE',)),
            ('?sig=AZURE_ELLIPSIS_FIXTURE%3D&sv=2024-11-04…', ('AZURE_ELLIPSIS_FIXTURE',)),
            ("?sv=2024-11-04&rscd=attachment;filename='sample(1).txt'&sig=AZURE_DISPOSITION_FIXTURE%3D",
             ('AZURE_DISPOSITION_FIXTURE',)),
            ('Use (?sig=AZURE_AFTER_PAREN_FIXTURE%3D&sv=2024-11-04).Next', ('AZURE_AFTER_PAREN_FIXTURE',)),
            ('?X-Amz-Signature=AWS_QUERY_SIGNATURE_FIXTURE&X-Amz-Algorithm=AWS4-HMAC-SHA256',
             ('AWS_QUERY_SIGNATURE_FIXTURE',)),
            ('X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Signature=GOOGLE_QUERY_SIGNATURE_FIXTURE',
             ('GOOGLE_QUERY_SIGNATURE_FIXTURE',)),
            ('?Signature=CLOUDFRONT_SIGNATURE_FIXTURE&Key-Pair-Id=fixture', ('CLOUDFRONT_SIGNATURE_FIXTURE',)),
            ('Endpoint=sb://example.invalid/;SharedAccessKeyName=example;SharedAccessKey=SHARED_KEY_FIXTURE==;',
             ('SHARED_KEY_FIXTURE',)),
            ('Driver={ODBC Fixture};Server=example.invalid;Uid=owner;Pwd=ODBC_PASSWORD_FIXTURE;Encrypt=yes',
             ('ODBC_PASSWORD_FIXTURE',)),
            ('Server=example.invalid;Pwd=prefix ODBC_PLAIN_SUFFIX_FIXTURE;Encrypt=yes', ('ODBC_PLAIN_SUFFIX_FIXTURE',)),
            ('Server=example.invalid;Pwd=prefix ODBC_LAST_SUFFIX_FIXTURE', ('ODBC_LAST_SUFFIX_FIXTURE',)),
            ('Server=example.invalid;Pwd={start;ODBC_BRACE_FIXTURE}}end};Encrypt=yes', ('ODBC_BRACE_FIXTURE',)),
            ('Server=example.invalid;Password="start;ODBC_QUOTED_FIXTURE";Encrypt=yes', ('ODBC_QUOTED_FIXTURE',)),
            (r'export PASSWORD=prefix\;SHELL_ESCAPED_SEPARATOR_FIXTURE', ('SHELL_ESCAPED_SEPARATOR_FIXTURE',)),
            ("export PASSWORD=prefix';SHELL_QUOTED_SEPARATOR_FIXTURE'", ('SHELL_QUOTED_SEPARATOR_FIXTURE',)),
            ('users:\n- name: admin\n  user:\n    client-key-data: KUBECONFIG_KEY_FIXTURE', ('KUBECONFIG_KEY_FIXTURE',)),
            ('{\"clientKeyData\": \"KUBECONFIG_JSON_KEY_FIXTURE\"}', ('KUBECONFIG_JSON_KEY_FIXTURE',)),
            ('client-key-data: |-\n  KUBECONFIG_BLOCK_FIXTURE\n  SECOND_BLOCK_LINE_FIXTURE',
             ('KUBECONFIG_BLOCK_FIXTURE', 'SECOND_BLOCK_LINE_FIXTURE')),
            ('password: |- # literal credential\n  YAML_COMMENT_FIXTURE', ('YAML_COMMENT_FIXTURE',)),
            ('password: &field >- # folded credential\n\n  YAML_BLANK_START_FIXTURE\n\n  YAML_BLANK_MIDDLE_FIXTURE',
             ('YAML_BLANK_START_FIXTURE', 'YAML_BLANK_MIDDLE_FIXTURE')),
            ('password: first YAML_PLAIN_SUFFIX_FIXTURE\n  YAML_PLAIN_CONTINUATION_FIXTURE',
             ('YAML_PLAIN_SUFFIX_FIXTURE', 'YAML_PLAIN_CONTINUATION_FIXTURE')),
            ('[database]\ndb_password = first INI_PLAIN_SUFFIX_FIXTURE\n    INI_CONTINUATION_FIXTURE'
             '\n; comment\n\tINI_AFTER_COMMENT_FIXTURE\ndriver = local',
             ('INI_PLAIN_SUFFIX_FIXTURE', 'INI_CONTINUATION_FIXTURE', 'INI_AFTER_COMMENT_FIXTURE')),
            ('db_password = """\nTOML_LITERAL_FIXTURE\n"""\ndriver = local', ('TOML_LITERAL_FIXTURE',)),
            ("db_password = '''\nTOML_SINGLE_QUOTE_FIXTURE\n'''\ndriver = local", ('TOML_SINGLE_QUOTE_FIXTURE',)),
            ('db_password = """\n""\\\n"\nTOML_FALSE_CLOSER_FIXTURE\n"""', ('TOML_FALSE_CLOSER_FIXTURE',)),
            ('PASSWORD="first\nSHELL_MULTILINE_QUOTE_FIXTURE\n"', ('SHELL_MULTILINE_QUOTE_FIXTURE',)),
            ('settings: {password: first YAML_FLOW_SUFFIX_FIXTURE, type: private}', ('YAML_FLOW_SUFFIX_FIXTURE',)),
            ('password = <<EOT\nHCL_HEREDOC_FIXTURE\nEOT\nname = fixture', ('HCL_HEREDOC_FIXTURE',)),
            ('  api_token = <<-END_VALUE\r\n    HCL_INDENTED_FIXTURE\r\n  END_VALUE', ('HCL_INDENTED_FIXTURE',)),
            ('password = <<EOT\neot\n EOT\nEOT \nHCL_FALSE_DELIMITER_FIXTURE\nEOT', ('HCL_FALSE_DELIMITER_FIXTURE',)),
            ('password = <<EOT\nE\\\nOT\nHCL_FOLDED_FALSE_DELIMITER_FIXTURE\nEOT',
             ('HCL_FOLDED_FALSE_DELIMITER_FIXTURE',)),
            ("PASSWORD=$(cat <<'EOF'\nSHELL_HEREDOC_FIXTURE\nEOF\n)", ('SHELL_HEREDOC_FIXTURE',)),
            ("PASSWORD=$(cat<<'EOF'\nSHELL_ADJACENT_FIXTURE\nEOF\n)", ('SHELL_ADJACENT_FIXTURE',)),
            ("PASSWORD=$(\n<<'EOF' cat\nSHELL_REDIRECT_FIRST_FIXTURE\nEOF\n)", ('SHELL_REDIRECT_FIRST_FIXTURE',)),
            ("PASSWORD=\"$(cat <<A <<B\nSHELL_FIRST_BODY_FIXTURE\nA\nSHELL_SECOND_BODY_FIXTURE\nB\n)\"",
             ('SHELL_FIRST_BODY_FIXTURE', 'SHELL_SECOND_BODY_FIXTURE')),
            ("PASSWORD=`cat <<'EOF'\nSHELL_BACKTICK_FIXTURE\nEOF\n`", ('SHELL_BACKTICK_FIXTURE',)),
            ("PASSWORD=<(cat <<'EOF'\nSHELL_PROCESS_SUBSTITUTION_FIXTURE\nEOF\n)",
             ('SHELL_PROCESS_SUBSTITUTION_FIXTURE',)),
            ('{\n\"client_secret\":\n\"JSON_SAME_INDENT_FIXTURE\"\n}', ('JSON_SAME_INDENT_FIXTURE',)),
            ('<server><username>owner</username><password>MAVEN_PASSWORD_FIXTURE</password></server>',
             ('MAVEN_PASSWORD_FIXTURE',)),
            ('<m:password><![CDATA[XML MULTILINE\nPASSWORD_FIXTURE]]></m:password>', ('PASSWORD_FIXTURE',)),
            ('machine example.invalid login owner password NETRC_PASSWORD_FIXTURE', ('NETRC_PASSWORD_FIXTURE',)),
            ('default login owner\n  password "NETRC QUOTED FIXTURE"', ('NETRC QUOTED FIXTURE',)),
            ('machine example.invalid login owner password prefix,NETRC_COMMA_FIXTURE', ('NETRC_COMMA_FIXTURE',)),
            ('machine example.invalid login owner password prefix;NETRC_SEMICOLON_FIXTURE', ('NETRC_SEMICOLON_FIXTURE',)),
            ('machine example.invalid login owner password prefix]NETRC_BRACKET_FIXTURE', ('NETRC_BRACKET_FIXTURE',)),
            ('machine example.invalid login owner password =prefix;NETRC_INITIAL_SYMBOL_FIXTURE',
             ('NETRC_INITIAL_SYMBOL_FIXTURE',)),
            (r'machine example.invalid login owner password prefix\ NETRC_ESCAPED_SPACE_FIXTURE',
             ('NETRC_ESCAPED_SPACE_FIXTURE',)),
            ('password NETRC_STANDALONE_FIXTURE', ('NETRC_STANDALONE_FIXTURE',)),
            ('machine example.invalid login owner\npassword = NETRC_ASSIGNMENT_FIXTURE', ('NETRC_ASSIGNMENT_FIXTURE',)),
            (f'Encoded key: {encoded_pem}', (encoded_pem,)),
            *(('Encoded key:\n' + '\n'.join(lines), lines) for lines in wrapped_pems),
            ('client-key-data: >-\n  ' + '\n  '.join(wrapped_pems[0]), wrapped_pems[0]),
            ('eyJHEADER.password.signature', ('eyJHEADER',)),
            ('Stripe returned sk_live_STRIPE_SECRET_FIXTURE and rk_test_STRIPE_RESTRICTED_FIXTURE',
             ('STRIPE_SECRET_FIXTURE', 'STRIPE_RESTRICTED_FIXTURE')),
            ('SendGrid returned SG.' + 'X' * 22 + '.SENDGRID_SECRET_FIXTURE_' + 'Y' * 20,
             ('SENDGRID_SECRET_FIXTURE', 'X' * 22)),
            ('Telegram bot 123456789:TELEGRAM_TOKEN_FIXTURE_' + 'Z' * 12,
             ('123456789', 'TELEGRAM_TOKEN_FIXTURE')),
            ('Route bot987654321:TELEGRAM_BOT_ROUTE_FIXTURE_' + 'Z' * 8 + '/getMe',
             ('987654321', 'TELEGRAM_BOT_ROUTE_FIXTURE')),
            ('Webhook secret whsec_WEBHOOK_SECRET_FIXTURE', ('WEBHOOK_SECRET_FIXTURE',)),
            ('Token xoxb-SLACK_FIXTURE, npm_NPM_TOKEN_FIXTURE, glpat-GITLAB_FIXTURE, pypi-PYPI_FIXTURE',
             ('SLACK_FIXTURE', 'NPM_TOKEN_FIXTURE', 'GITLAB_FIXTURE', 'PYPI_FIXTURE')),
            ('Token ya29.GOOGLE_OAUTH_FIXTURE and hf_HUGGINGFACE_FIXTURE',
             ('GOOGLE_OAUTH_FIXTURE', 'HUGGINGFACE_FIXTURE')),
            ('Tokens dckr_pat_DOCKER_FIXTURE, lin_api_LINEAR_FIXTURE, ntn_NOTION_FIXTURE',
             ('DOCKER_FIXTURE', 'LINEAR_FIXTURE', 'NOTION_FIXTURE')),
            ('1Password service account ' + service_token, ('Q2ZXY5Kw', 'SERVICE_ACCOUNT_END')),
            ('Bearer value ops_eyJHEADER..FIXTURE_IV.FIXTURE_CIPHERTEXT.FIXTURE_TAG',
             ('FIXTURE_IV', 'FIXTURE_CIPHERTEXT', 'FIXTURE_TAG')),
            ('Token ' + jose_header + '.JOSE_CLAIMS_FIXTURE.JOSE_SIGNATURE_FIXTURE',
             ('JOSE_CLAIMS_FIXTURE', 'JOSE_SIGNATURE_FIXTURE')),
            ('Token custom_stack_' + jose_header + '.PREFIXED_CLAIMS_FIXTURE.PREFIXED_SIGNATURE_FIXTURE',
             ('PREFIXED_CLAIMS_FIXTURE', 'PREFIXED_SIGNATURE_FIXTURE')),
            ('Token ops_' + jose_header + '..JOSE_IV_FIXTURE.JOSE_CIPHERTEXT_FIXTURE.JOSE_TAG_FIXTURE',
             ('JOSE_IV_FIXTURE', 'JOSE_CIPHERTEXT_FIXTURE', 'JOSE_TAG_FIXTURE')),
            ('Token ' + discord_header + '.Ab12CD.DISCORD_SIGNATURE_FIXTURE_ABCDEF.',
             (discord_header, 'DISCORD_SIGNATURE_FIXTURE')),
            ('Bearer v4.local.PASETO_LOCAL_FIXTURE_ABCDEFGHIJKLMNOPQRSTUVWXYZ', ('PASETO_LOCAL_FIXTURE',)),
            ('Bearer v4.public.PASETO_PUBLIC_FIXTURE_ABCDEFGHIJKLMNOPQRSTUVWXYZ.PASETO_FOOTER_FIXTURE',
             ('PASETO_PUBLIC_FIXTURE', 'PASETO_FOOTER_FIXTURE')),
            ('Identity k4.secret.PASERK_SECRET_FIXTURE_ABCDEFGHIJKLMNOPQRSTUVWXYZ', ('PASERK_SECRET_FIXTURE',)),
            ('Terraform bearer atlasv1.TERRAFORM_BEARER_FIXTURE_ABCDEFGHIJKLMNOPQRSTUVWXYZ',
             ('TERRAFORM_BEARER_FIXTURE',)),
            ('Terraform token exampleTk12345.atlasv1.TERRAFORM_FULL_FIXTURE_ABCDEFGHIJKLMNOPQRSTUVWXYZ',
             ('exampleTk12345', 'TERRAFORM_FULL_FIXTURE')),
            *(
                (f'Tailscale tskey-{kind}-exampleID-TEST_FIXTURE_NOT_A_TOKEN',
                 (f'tskey-{kind}-exampleID', 'TEST_FIXTURE_NOT_A_TOKEN'))
                for kind in ('api', 'auth', 'client', 'scim', 'webhook')
            ),
            ('Databricks ' + databricks_pat, (databricks_pat,)),
            ('Keep Pulumi setup: (' + pulumi_pat + '), then use the selected stack.', (pulumi_pat,)),
            ('New Relic ' + new_relic_key, (new_relic_key,)),
            (escaped_json, ('ESCAPED_JSON_FIXTURE', 'ESCAPED_JSON_SUFFIX')),
            (unicode_key, ('ESCAPED_JSON_FIXTURE', 'ESCAPED_JSON_SUFFIX')),
            (escaped_json_key, ('ESCAPED_JSON_FIXTURE', 'ESCAPED_JSON_SUFFIX')),
            (json.dumps(escaped_json)[1:-1], ('ESCAPED_JSON_FIXTURE', 'ESCAPED_JSON_SUFFIX')),
            ('aws configure set aws_secret_access_key ' + aws_secret, (aws_secret,)),
            ("aws --profile 'example' configure set 'default.aws_secret_access_key' " + aws_secret,
             (aws_secret,)),
            ("aws.exe configure set 'profile.example profile.aws_secret_access_key' " + aws_secret,
             (aws_secret,)),
            ('aws configure set --profile example aws_session_token "AWS_SESSION_FIXTURE" --region us-west-2',
             ('AWS_SESSION_FIXTURE',)),
            ("aws configure set aws_secret_access_key prefix$(printf '%s' 'AWS_SUBSTITUTION_FIXTURE')",
             ('AWS_SUBSTITUTION_FIXTURE',)),
            ('aws --profile $(printf example) configure set aws_session_token AWS_DYNAMIC_PROFILE_FIXTURE',
             ('AWS_DYNAMIC_PROFILE_FIXTURE',)),
            ('aws configure set --profile $(printf example) aws_session_token AWS_MIDDLE_PROFILE_FIXTURE',
             ('AWS_MIDDLE_PROFILE_FIXTURE',)),
            ('aws --profile=$(printf example) configure set aws_secret_access_key AWS_ATTACHED_PROFILE_FIXTURE',
             ('AWS_ATTACHED_PROFILE_FIXTURE',)),
            ('aws configure set aws_session_token --profile $(printf example) AWS_LATE_PROFILE_FIXTURE',
             ('AWS_LATE_PROFILE_FIXTURE',)),
            ('key=aws_secret_access_key; aws configure set "$key" AWS_VARIABLE_KEY_FIXTURE',
             ('AWS_VARIABLE_KEY_FIXTURE',)),
            ('key=aws_session_token; aws configure set "profile.example.${key}" AWS_SCOPED_VARIABLE_FIXTURE',
             ('AWS_SCOPED_VARIABLE_FIXTURE',)),
            ('key=aws_session_token; aws --profile $(printf example) configure set "$key" AWS_COMBINED_FIXTURE',
             ('AWS_COMBINED_FIXTURE',)),
            ('key=aws_session_token; aws configure set --profile $(printf example) '
             '"profile.example.${key}" AWS_COMBINED_SCOPED_FIXTURE',
             ('AWS_COMBINED_SCOPED_FIXTURE',)),
            ('mysql -pMYSQL_ATTACHED_FIXTURE -P 3306 sampledb', ('MYSQL_ATTACHED_FIXTURE',)),
            ('mysql -rpMYSQL_WITH_RAW_FLAG_FIXTURE -P 3306 sampledb', ('MYSQL_WITH_RAW_FLAG_FIXTURE',)),
            ('mysql -wpMYSQL_WAIT_FIXTURE -P 3306 sampledb', ('MYSQL_WAIT_FIXTURE',)),
            ('mariadb "-wpMYSQL_MARIADB_WAIT_FIXTURE" -P 3306 sampledb', ('MYSQL_MARIADB_WAIT_FIXTURE',)),
            ('mysqldump -dpMYSQL_DUMP_FIXTURE sampledb', ('MYSQL_DUMP_FIXTURE',)),
            ('mariadb-dump -dpMYSQL_MARIADB_DUMP_FIXTURE sampledb', ('MYSQL_MARIADB_DUMP_FIXTURE',)),
            ('mysqldump -e -pMYSQL_EXTENDED_INSERT_FIXTURE sampledb', ('MYSQL_EXTENDED_INSERT_FIXTURE',)),
            ('mariadb-dump -epMYSQL_BUNDLED_INSERT_FIXTURE sampledb', ('MYSQL_BUNDLED_INSERT_FIXTURE',)),
            ('mysqlimport -DpMYSQL_IMPORT_FIXTURE sampledb sample.csv', ('MYSQL_IMPORT_FIXTURE',)),
            ('mysql < query.sql -pMYSQL_INPUT_REDIRECT_FIXTURE sampledb', ('MYSQL_INPUT_REDIRECT_FIXTURE',)),
            ('mysql 2>/dev/null -wpMYSQL_FD_REDIRECT_FIXTURE -P 3306 sampledb', ('MYSQL_FD_REDIRECT_FIXTURE',)),
            ('mysql<query.sql -pMYSQL_JOINED_INPUT_FIXTURE sampledb', ('MYSQL_JOINED_INPUT_FIXTURE',)),
            ('mysqldump>dump.sql -dpMYSQL_JOINED_OUTPUT_FIXTURE sampledb', ('MYSQL_JOINED_OUTPUT_FIXTURE',)),
            ('mysql&>result.log -pMYSQL_JOINED_STREAMS_FIXTURE sampledb', ('MYSQL_JOINED_STREAMS_FIXTURE',)),
            ('mysql <$(printf source) -pMYSQL_DYNAMIC_REDIRECT_FIXTURE sampledb',
             ('MYSQL_DYNAMIC_REDIRECT_FIXTURE',)),
            ("mariadb -vNp'MYSQL_QUOTED_FIXTURE with whitespace' sampledb", ('MYSQL_QUOTED_FIXTURE',)),
            ('mysqldump "--password2=MYSQL_MULTIFACTOR_FIXTURE" sampledb', ('MYSQL_MULTIFACTOR_FIXTURE',)),
            ("mysql -pMYSQL_PREFIX$(printf '%s' 'MYSQL_SUBSTITUTION_FIXTURE') sampledb",
             ('MYSQL_PREFIX', 'MYSQL_SUBSTITUTION_FIXTURE')),
            ('mysql -h $(printf example) -pMYSQL_OPAQUE_HOST_FIXTURE sampledb',
             ('MYSQL_OPAQUE_HOST_FIXTURE',)),
            ('redis-cli -a REDIS_PASSWORD_FIXTURE PING', ('REDIS_PASSWORD_FIXTURE',)),
            ("redis-cli -h localhost -p 6379 '--pass' 'REDIS_QUOTED_FIXTURE value' PING",
             ('REDIS_QUOTED_FIXTURE',)),
            ('redis-cli<test.in --pass=REDIS_REDIRECT_FIXTURE PING', ('REDIS_REDIRECT_FIXTURE',)),
            ('redis-cli --pass 2>/dev/null REDIS_INTERLEAVED_REDIRECT_FIXTURE PING',
             ('REDIS_INTERLEAVED_REDIRECT_FIXTURE',)),
            ("redis-cli -h $(printf localhost) -a REDIS_DYNAMIC_HOST_FIXTURE PING",
             ('REDIS_DYNAMIC_HOST_FIXTURE',)),
            ("valkey-cli -a prefix$(printf '%s' REDIS_DYNAMIC_SECRET_FIXTURE) PING",
             ('REDIS_DYNAMIC_SECRET_FIXTURE',)),
            ("REDISCLI_AUTH='REDIS_ENV_FIXTURE value' redis-cli PING", ('REDIS_ENV_FIXTURE',)),
            ('REDISCLI_AUTH=$(printf %s REDIS_DYNAMIC_ENV_FIXTURE) redis-cli PING',
             ('REDIS_DYNAMIC_ENV_FIXTURE',)),
            ('env "REDISCLI_AUTH=start REDIS_QUOTED_ASSIGNMENT_FIXTURE" redis-cli PING',
             ('REDIS_QUOTED_ASSIGNMENT_FIXTURE',)),
            ("env 'VALKEYCLI_AUTH=start VALKEY_QUOTED_ASSIGNMENT_FIXTURE' valkey-cli PING",
             ('VALKEY_QUOTED_ASSIGNMENT_FIXTURE',)),
            ('export "REDISCLI_AUTH=start REDIS_QUOTED_EXPORT_FIXTURE"; redis-cli PING',
             ('REDIS_QUOTED_EXPORT_FIXTURE',)),
            ('redis-cli -u rediss://default:REDIS_URI_FIXTURE@host.example/0 PING', ('REDIS_URI_FIXTURE',)),
            ('redis-cli AUTH REDIS_AUTH_FIXTURE', ('REDIS_AUTH_FIXTURE',)),
            ('redis-cli --raw AUTH example-user REDIS_ACL_AUTH_FIXTURE', ('REDIS_ACL_AUTH_FIXTURE',)),
            ('redis-cli AUTH REDIS_COMMENT_FIXTURE # preserve this comment', ('REDIS_COMMENT_FIXTURE',)),
            ('redis-cli AUTH default REDIS_ACL_COMMENT_FIXTURE # preserve this comment', ('REDIS_ACL_COMMENT_FIXTURE',)),
            ("redis-cli AUTH '#REDIS_QUOTED_HASH_FIXTURE'", ('REDIS_QUOTED_HASH_FIXTURE',)),
            ("redis-cli --quoted-input '\"AUTH\"' REDIS_QUOTED_INPUT_FIXTURE", ('REDIS_QUOTED_INPUT_FIXTURE',)),
            (r'''redis-cli --quoted-input HELLO 3 'A"\x55TH"' default REDIS_QUOTED_HELLO_FIXTURE''',
             ('REDIS_QUOTED_HELLO_FIXTURE',)),
            ('redis-cli HELLO 3 SETNAME example AUTH default REDIS_HELLO_FIXTURE', ('REDIS_HELLO_FIXTURE',)),
            ('redis-cli -x AUTH <<< REDIS_STDIN_FIXTURE', ('REDIS_STDIN_FIXTURE',)),
            ("<<<'REDIS_PREFIX_STDIN_FIXTURE' redis-cli -x AUTH", ('REDIS_PREFIX_STDIN_FIXTURE',)),
            ('<<<$(printf %s REDIS_PREFIX_DYNAMIC_STDIN_FIXTURE) redis-cli -x AUTH',
             ('REDIS_PREFIX_DYNAMIC_STDIN_FIXTURE',)),
            ('< <(printf %s REDIS_PREFIX_PROCESS_STDIN_FIXTURE) redis-cli -x AUTH',
             ('REDIS_PREFIX_PROCESS_STDIN_FIXTURE',)),
            ('redis-cli -X pass_arg AUTH default pass_arg <<< REDIS_TAGGED_STDIN_FIXTURE',
             ('REDIS_TAGGED_STDIN_FIXTURE',)),
            ('redis-cli -x AUTH <<END\nREDIS_HEREDOC_STDIN_FIXTURE\nEND', ('REDIS_HEREDOC_STDIN_FIXTURE',)),
            ('<<END redis-cli -x AUTH\nREDIS_PREFIX_HEREDOC_FIXTURE\nEND', ('REDIS_PREFIX_HEREDOC_FIXTURE',)),
            ('cat <<END | redis-cli -x AUTH\nREDIS_PIPE_HEREDOC_FIXTURE\nEND', ('REDIS_PIPE_HEREDOC_FIXTURE',)),
            ("redis-cli -x AUTH <<'EOF'\nEO\\\nF\nREDIS_QUOTED_HEREDOC_FIXTURE\nEOF",
             ('REDIS_QUOTED_HEREDOC_FIXTURE',)),
            ('redis-cli --askpass <<< REDIS_ASKPASS_FIXTURE', ('REDIS_ASKPASS_FIXTURE',)),
            ('redis-cli --cluster import dest:6379 --cluster-from src:6379 --cluster-from-askpass '
             '<<< REDIS_CLUSTER_ASKPASS_FIXTURE', ('REDIS_CLUSTER_ASKPASS_FIXTURE',)),
            ("printf '%s' REDIS_PIPE_STDIN_FIXTURE | redis-cli -x AUTH", ('REDIS_PIPE_STDIN_FIXTURE',)),
            ("printf '%s' REDIS_MULTILINE_STDIN_FIXTURE | # note\n redis-cli -x AUTH",
             ('REDIS_MULTILINE_STDIN_FIXTURE',)),
            ("printf '%s' REDIS_PIPE_COMMENT_STDIN_FIXTURE |\n# note\n redis-cli -x AUTH",
             ('REDIS_PIPE_COMMENT_STDIN_FIXTURE',)),
            ('redis-cli --cluster rebalance local.example:6379 --cluster-from-pass REDIS_CLUSTER_FIXTURE',
             ('REDIS_CLUSTER_FIXTURE',)),
            ('aws --profile $(printf example) sts get-caller-identity; '
             'sshpass -p NEIGHBOR_SSH_FIXTURE ssh example; aws configure set aws_session_token NEIGHBOR_AWS_FIXTURE',
             ('NEIGHBOR_SSH_FIXTURE', 'NEIGHBOR_AWS_FIXTURE')),
            ("sshpass -p 'SSHPASS_SPACED_FIXTURE with whitespace' ssh server.invalid",
             ('SSHPASS_SPACED_FIXTURE', 'with whitespace')),
            ('sshpass -p ,SSHPASS_LEADING_COMMA ssh server.invalid', ('SSHPASS_LEADING_COMMA',)),
            ('sshpass -p SSHPASS_COMMA,SSHPASS_SUFFIX ssh server.invalid', ('SSHPASS_COMMA', 'SSHPASS_SUFFIX')),
            ("sshpass -p$(printf '%s' 'SSHPASS_SUBSTITUTE') ssh server.invalid", ('SSHPASS_SUBSTITUTE',)),
            ("sshpass -p prefix$(printf '%s' 'SSHPASS_SUBSTITUTE_TAIL') ssh server.invalid",
             ('SSHPASS_SUBSTITUTE_TAIL',)),
            ("sshpass -pprefix$(printf '%s' 'SSHPASS_ATTACHED_SUBSTITUTE_TAIL') ssh server.invalid",
             ('SSHPASS_ATTACHED_SUBSTITUTE_TAIL',)),
            ('sshpass -vpSSHPASS_ATTACHED_FIXTURE ssh server.invalid', ('SSHPASS_ATTACHED_FIXTURE',)),
            ('sshpass "-pSSHPASS_QUOTED_OPTION_FIXTURE" ssh server.invalid', ('SSHPASS_QUOTED_OPTION_FIXTURE',)),
            ("sshpass '-p' 'SSHPASS_QUOTED_FLAG_FIXTURE' ssh server.invalid", ('SSHPASS_QUOTED_FLAG_FIXTURE',)),
            ("sshpass -v -P 'Password: ' -p'SSHPASS_CUSTOM_PROMPT_FIXTURE' ssh server.invalid",
             ('SSHPASS_CUSTOM_PROMPT_FIXTURE',)),
            ("sshpass '-v' '-P' 'Passcode' -p SSHPASS_QUOTED_PREFIX_FIXTURE ssh server.invalid",
             ('SSHPASS_QUOTED_PREFIX_FIXTURE',)),
            ("sshpass '-PPasscode' -p SSHPASS_QUOTED_INLINE_PREFIX ssh server.invalid",
             ('SSHPASS_QUOTED_INLINE_PREFIX',)),
            ('sshpass "-pSSHPASS_JOINED_OPTION"SSHPASS_JOINED_TAIL ssh server.invalid',
             ('SSHPASS_JOINED_OPTION', 'SSHPASS_JOINED_TAIL')),
            ("SSHPASS='SSHPASS_ENV_FIXTURE value' sshpass -e ssh server.invalid", ('SSHPASS_ENV_FIXTURE',)),
            ('env SSHPASS=,SSHPASS_ENV_EXTENDED sshpass -e ssh server.invalid', ('SSHPASS_ENV_EXTENDED',)),
            ("env SSHPASS=prefix$(printf '%s' 'SSHPASS_ENV_SUBSTITUTE_TAIL') sshpass -e ssh server.invalid",
             ('SSHPASS_ENV_SUBSTITUTE_TAIL',)),
            ('age identity: AGE-SECRET-KEY-1' + age_body, (age_body,)),
            ('Plugin identity: AGE-PLUGIN-YUBIKEY-1' + age_body, (age_body,)),
            ('Plugin identity: AGE-PLUGIN-NAME_WITH.DOTS+MORE-1QPZRY9', ('QPZRY9',)),
        )
        for raw, markers in fixtures:
            with self.subTest(markers=markers):
                text = 'Review the configuration.\n' + raw
                rows, _ = history_observations([session(('selected', text, text))], ['selected'])
                serialized = json.dumps([rows, _evidence(evidence_row(rows[0]))])
                for marker in markers:
                    self.assertNotIn(marker, serialized)

    def test_standalone_service_tokens_are_hidden_before_persistence_and_reflect(self):
        body = bytes(range(20, 40)).hex()
        grafana_body = 'Aa09' * 8
        grafana_token = f'glsa_{grafana_body}_a5b34f01'
        supabase_body = 'Aa09-_' * 3 + 'Bb8_'
        supabase_key = f'sb_secret_{supabase_body}_xY7_Zw-2'
        postman_id = bytes(range(12)).hex()
        postman_secret = bytes(range(12, 29)).hex()
        postman_api_key = f'PMAK-{postman_id}-{postman_secret}'
        postman_access_key = 'PMAT-' + 'abcdefg012345' * 2
        secrets = (*(prefix + body for prefix in ('squ_', 'sqp_', 'sqa_', 'sqb_')),
                   grafana_token, supabase_key, postman_api_key, postman_access_key,
                   postman_api_key.swapcase(), postman_access_key.swapcase())
        control = (f'Document identifiers squ_{body[:-1]}, artifact-sqp_{body}, glsa_{grafana_body[:-1]}_a5b34f01,\n'
                   f'the publishable key sb_publishable_{supabase_body}_xY7_Zw-2,\n'
                   f'and Postman labels PMAK-workspace, PMAK-{postman_id}-{postman_secret[:-1]}, '
                   f'artifact-{postman_api_key}, and {postman_access_key}-fixture.')
        text = 'Compare ' + ', '.join(f'({secret})' for secret in secrets) + f'.\n{control}'
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript(JOURNAL_SCHEMA)
            db.executescript(OBSERVATION_SCHEMA)
            rows, _ = history_observations([session(('selected', text, text))], ['selected'])
            _store_observations(db, rows)
            saved = db.execute('SELECT * FROM observations').fetchone()
            evidence = _evidence(saved)
            details = json.loads(saved['details'])
            for field in (saved['excerpt'], details['prompt'], details['answer'],
                          evidence['request'], evidence['answer'], evidence['feedback']):
                for secret in secrets:
                    self.assertNotIn(secret, field.replace(control, ''))
                self.assertIn(control, field)

    def test_historical_excerpt_preserves_config_siblings_outside_credential_blocks(self):
        text = ('- password: |-\n    FIRST_PRIVATE_FIXTURE\n  task: KEEP_TASK_FIXTURE\n'
                '  apiKey: >- # second block\n    SECOND_PRIVATE_FIXTURE\n  owner: KEEP_OWNER_FIXTURE')
        rows, _ = history_observations([session(('selected', text, text))], ['selected'])
        serialized = json.dumps([rows, _evidence(evidence_row(rows[0]))])
        for marker in ('FIRST_PRIVATE_FIXTURE', 'SECOND_PRIVATE_FIXTURE'):
            self.assertNotIn(marker, serialized)
        for marker in ('KEEP_TASK_FIXTURE', 'KEEP_OWNER_FIXTURE'):
            self.assertIn(marker, serialized)
        text = '[service]\npassword = FIRST_PRIVATE_FIXTURE\n\tSECOND_PRIVATE_FIXTURE\nowner = KEEP_OWNER_FIXTURE'
        rows, _ = history_observations([session(('selected', text, text))], ['selected'])
        serialized = json.dumps([rows, _evidence(evidence_row(rows[0]))])
        self.assertNotIn('FIRST_PRIVATE_FIXTURE', serialized)
        self.assertNotIn('SECOND_PRIVATE_FIXTURE', serialized)
        self.assertIn('KEEP_OWNER_FIXTURE', serialized)

    def test_historical_excerpt_preserves_sig_outside_signed_parameter_cluster(self):
        prompt = 'Compare the flags ?sig=keep-this-label&sv=application-version.'
        rows, _ = history_observations([session(('selected', prompt, 'Confirmed.'))], ['selected'])
        self.assertIn('sig=keep-this-label', _evidence(evidence_row(rows[0]))['request'])
        prompt = 'Use (?sig=SECRET_FIXTURE%3D&sv=2024-11-04).'
        rows, _ = history_observations([session(('selected', prompt, 'Confirmed.'))], ['selected'])
        self.assertIn('([redacted]).', _evidence(evidence_row(rows[0]))['request'])

    def test_holdout_excludes_original_prompt_after_excerpt_transforms(self):
        for prompt in (
            'Check every archived worksheet and explain the result. ' + 'Keep all evidence independent. ' * 34,
            'Check the file under /home/example/workbook.xlsx and explain the result.',
        ):
            with self.subTest(prompt=prompt[:50]), closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.executescript(JOURNAL_SCHEMA)
                db.executescript(OBSERVATION_SCHEMA)
                rows, _ = history_observations([session(('holdout', prompt, 'Review finished.'))],
                                               turn_ids=['holdout'])
                _store_observations(db, rows)
                saved = db.execute('SELECT * FROM observations').fetchall()
                self.assertEqual(len(saved), 1)
                self.assertNotEqual(json.loads(saved[0]['details'])['prompt'], prompt)
                self.assertEqual(_without_holdout(db, saved, [{'id': 'case-1', 'prompt': prompt}]), [])

    def test_import_requires_the_native_cwd_to_use_the_same_policy(self):
        root = Path('/home/owner')
        config = {'root': root, 'scope': 'home', 'fingerprint': 'home-policy'}
        with patch('scripts.learning_history.config_for', return_value=config):
            _check_session_scope(config, root / 'notes')
        nested = {'root': root / 'project', 'scope': 'project', 'fingerprint': 'project-policy'}
        for policy in (nested, None):
            with patch('scripts.learning_history.config_for', return_value=policy):
                with self.assertRaisesRegex(ValueError, 'different or disabled Learning scope'):
                    _check_session_scope(config, root / 'project')

    def test_explicit_standalone_rule_preserves_its_own_provenance(self):
        text = 'Remember this rule: For future sessions, always preserve the owner label in meeting action lists.'
        data = [session(('unrelated', 'Look up internal inventory figures.', 'Here are the internal figures.'),
                        ('turn-1', text, 'I will remember.'))]
        rows, inspected = history_observations(data)
        self.assertEqual(inspected, 2)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['session'], 'session-1')
        self.assertEqual(row['turn'], 'turn-1')
        self.assertEqual(row['feedback_turn'], 'turn-1')
        self.assertEqual(row['details']['review_turn'], 'turn-1')
        self.assertEqual(row['details']['prompt'], text)
        self.assertEqual(row['details']['answer'], '')
        self.assertFalse(row['details']['historical_context'])
        self.assertIn('preserve the owner', row['excerpt'])
        russian = 'Запомни: Для будущих сессий, всегда сохраняй владельца в списке задач.'
        rows, _ = history_observations([session(('turn-ru', russian, 'Запомнил.'))])
        self.assertFalse(rows[0]['details']['historical_context'])

    def test_coordinated_archived_directives_keep_common_scope_and_queue_once(self):
        examples = (
            'Remember: For future sessions, always preserve source dates and verify row counts.',
            'Remember: For future sessions, always preserve source dates and verify `counts`.',
            'Remember: For future sessions, always preserve source dates and report errors.',
            'Remember: For future sessions, when exporting, always preserve source dates and verify row counts.',
            'Запомни: Для будущих сессий, всегда сохраняй время инцидента и указывай владельца.',
            'Запомни: Для будущих сессий, всегда сохраняй время инцидента и сообщай владельцу.',
        )
        for text in examples:
            with self.subTest(text=text), closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.executescript(JOURNAL_SCHEMA)
                db.executescript(OBSERVATION_SCHEMA)
                data = [session(('unrelated', 'Look up internal inventory figures.', 'Internal figures.'),
                                ('teaching', text, 'I will remember.'))]
                rows, _ = history_observations(data)
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(row['turn'], 'teaching')
                self.assertEqual(row['details']['prompt'], text)
                self.assertEqual(row['details']['answer'], '')
                self.assertFalse(row['details']['historical_context'])
                inserted, queued = _store_observations(db, rows)
                self.assertEqual((inserted, len(queued)), (1, 1))
                saved = db.execute('SELECT * FROM observations').fetchone()
                self.assertEqual(saved['kind'], 'correction')
                self.assertEqual(_evidence(saved)['kind'], 'user_rule')
                self.assertEqual(_store_observations(db, rows), (0, queued))
                self.assertEqual(db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0], 1)

    def test_separately_scoped_archived_directive_stays_review_only(self):
        examples = (
            'Remember: For future sessions, always preserve source dates and for migrations, verify row counts.',
            'Remember: For future sessions, always preserve source dates and for migrations verify row counts.',
            'Remember: For future sessions, always preserve source dates and when exporting verify row counts.',
            'Remember: For future sessions, always preserve source dates and verify row counts when exporting.',
            'Remember: For future sessions, always preserve source dates and verify row counts while exporting.',
            'Remember: For future sessions, always preserve source dates and verify row counts after exporting.',
            'Remember: For future sessions, always preserve source dates if reporting and include row counts.',
            'Remember: For future sessions, always preserve source dates and include row counts only in internal reports.',
            'Remember: For future sessions, always preserve source dates and include row counts in dry runs.',
            'Remember: For future sessions, always preserve source dates and include row counts on migration days.',
            'Remember: For future sessions, always preserve source dates and include row counts on Mondays.',
            'Remember: For future sessions, always preserve source dates and include row counts in production.',
            'Remember: For future sessions, always preserve source dates and include row counts as long as the input is complete.',
            'Remember: For future sessions, always preserve source dates and please verify row counts when exporting.',
            'Remember: For future sessions, when exporting always remove source dates, always also include owner labels and preserve row counts.',
            'Remember: For future sessions, when exporting delete drafts, always also include owner labels and preserve row counts.',
            'Remember: For future sessions, when exporting purge source dates, always also include owner labels and preserve row counts.',
            'Запомни: Для будущих сессий, всегда сохраняй время инцидента, а при миграции, указывай владельца.',
        )
        for text in examples:
            with self.subTest(text=text):
                rows, _ = history_observations([session(('teaching', text, 'Understood.'))])
                self.assertEqual(len(rows), 1)
                self.assertTrue(rows[0]['details']['historical_context'])
                rows[0]['details']['historical_context'] = False
                self.assertEqual(_evidence(evidence_row(rows[0]))['kind'], 'historical_context')

    def test_one_archived_directive_can_have_objects_exceptions_and_literals(self):
        examples = (
            'Remember: For future sessions, always preserve dates and owners except in drafts.',
            'Remember: For future sessions, include the author and always the actual approver when one exists.',
            'Remember: For future sessions, always include authors and always owners.',
            'Remember: For future sessions, always show the application behavior and use cases in the design doc.',
            'Remember: For future sessions, always use the phrase "write and verify outputs" in examples.',
            'Запомни: Для будущих сессий, всегда сохраняй название «Проверяй и записывай отчёты».',
            'Запомни: Для будущих сессий, всегда включай авторов и всегда владельцев.',
        )
        for text in examples:
            with self.subTest(text=text):
                rows, _ = history_observations([session(('teaching', text, 'Understood.'))])
                self.assertEqual(len(rows), 1)
                self.assertFalse(rows[0]['details']['historical_context'])

    def test_unselected_task_and_assistant_recommendation_are_not_rules(self):
        data = [session(('task', 'Make an action list for this meeting.',
                         'For future meetings, always preserve the owner label.'),
                        ('question', 'Should we always preserve the owner label?', 'Yes.'))]
        rows, inspected = history_observations(data)
        self.assertEqual(inspected, 2)
        self.assertEqual(rows, [])

    def test_temporary_or_withheld_teaching_stays_review_only(self):
        for text in (
            'Remember this rule: Always use Spanish in summaries for this session only.',
            'Remember this rule: Always write in Spanish for the remainder of our conversation.',
            "Remember this rule: Always use Spanish for the remainder of today's session.",
            'Remember this rule: Always use Spanish. Forget this rule when we finish.',
            'Remember this rule: Always include timestamps without saving this rule.',
            'Remember this rule: For future sessions, never store this instruction.',
            'Remember: Always preserve the owner label in meeting action lists.',
            'Remember: For future sessions, always use Spanish until we finish chatting.',
            'Remember: For future sessions, always use Spanish for this particular task only.',
            'Remember: For future sessions, always preserve source dates and include owners in the present session.',
            'Remember: For future sessions, always preserve source dates and include owners in our session.',
            'Remember: For future sessions, always preserve source dates and include owners in the ongoing session.',
            'Remember: For future sessions, always use Spanish for the next fifteen minutes.',
            'Remember: For future sessions, always use Spanish for a week.',
            'Remember: For future chats, always use Spanish for one reply only.',
            'Запомни: Всегда пиши сводки по-русски только на время нашей беседы.',
            'Запомни: Для будущих сессий, всегда пиши по-русски ровно один ответ.',
            'Запомни: Для будущих сессий, всегда пиши по-русски на месяц.',
        ):
            with self.subTest(text=text):
                data = [session(('turn-1', text, 'Understood.'))]
                self.assertEqual(history_observations(data)[0], [])
                rows, _ = history_observations(data, ['turn-1'])
                self.assertEqual(len(rows), 1)
                self.assertTrue(rows[0]['details']['historical_context'])
                self.assertEqual(_evidence(evidence_row(rows[0]))['kind'], 'historical_context')
                # Previously stored corrections also lose automatic authority.
                rows[0]['details']['historical_context'] = False
                self.assertEqual(_evidence(evidence_row(rows[0]))['kind'], 'historical_context')

    def test_explicit_selection_is_context_not_proof_for_automatic_publication(self):
        text = 'Always preserve the owner label in this meeting action list.'
        data = [session(('task', text, 'Completed.'), ('other', 'Another task.', 'Done.'))]
        rows, _ = history_observations(data, turn_ids=['task'])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['turn'], 'task')
        self.assertTrue(rows[0]['details']['historical_context'])
        row = evidence_row(rows[0])
        self.assertEqual(_evidence(row)['kind'], 'historical_context')
        with self.assertRaises(ValueError):
            basic_evidence([row], {'source_ids': [42], 'rule': text}, text)

    def test_unknown_selection_fails_instead_of_silently_importing(self):
        with self.assertRaises(ValueError):
            history_observations([session(('known', 'Make an action list.', 'Done.'))],
                                 turn_ids=['missing'])

    def test_selected_turn_without_prompt_identity_does_not_abort_import(self):
        data = [session(('reaction', '👍', 'Understood.'),
                        ('task', 'Make an action list for this meeting.', 'Done.'))]
        rows, inspected = history_observations(data, ['reaction', 'task'])
        self.assertEqual(inspected, 2)
        self.assertEqual([row['turn'] for row in rows], ['task'])

    def test_sensitive_or_truncated_rule_is_never_automatic(self):
        for text in (
            'Remember this rule: For future sessions, always use api_key=sk-secret123456789 for meeting summaries.',
            'Remember this rule: For future sessions, always preserve the owner label in meeting summaries. ' + 'x' * 2000,
        ):
            with self.subTest(text=text[:80]):
                rows, _ = history_observations([session(('sensitive', text, 'Done.'))])
                self.assertEqual(rows, [])

    def test_selected_context_redacts_secrets_in_all_exported_fields(self):
        secret = 'sk-secret123456789'
        data = [session(('sensitive', f'Investigate api_key={secret} in this report.',
                         f'The api_key={secret} was exposed.'))]
        rows, _ = history_observations(data, turn_ids=['sensitive'])
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['details']['historical_context'])
        self.assertNotIn(secret, json.dumps(rows))

    def test_sshpass_password_redaction_preserves_the_ssh_port(self):
        for prefix in (
            'sshpass -p ,SSH_PASS_FIXTURE,SSH_PASS_TAIL',
            "sshpass '-v' '-P' 'Password: ' -p SSH_PASS_FIXTURE",
            "SSHPASS='SSH_PASS_FIXTURE and SSH_PASS_TAIL' sshpass -e",
            'sshpass -p "${SSH_PASS_FIXTURE}"',
        ):
            with self.subTest(prefix=prefix):
                value = f'{prefix} ssh -p 2222 localhost.'
                rows, _ = history_observations([session(('task', value, 'Understood.'))], ['task'])
                excerpt = rows[0]['excerpt']
                self.assertIn('ssh -p 2222 localhost', excerpt)
                self.assertIn('[redacted]', excerpt)
                self.assertNotIn('SSH_PASS_FIXTURE', excerpt)
                self.assertNotIn('SSH_PASS_TAIL', excerpt)

    def test_escaped_json_redaction_preserves_sibling_fields(self):
        for secret in ('SECRET_JSON_VALUE', 'SECRET_JSON_VALUE\\', 'SECRET_JSON_VALUE"TAIL\\'):
            value = json.dumps({'client_secret': secret, 'visible': 'keep-me'}).replace(
                'client_secret', r'client_secre\u0074')
            for layers in range(4):
                with self.subTest(secret=secret, layers=layers):
                    rows, _ = history_observations([session(('task', value, value))], ['task'])
                    row = _evidence(evidence_row(rows[0]))
                    for field in ('request', 'answer', 'feedback'):
                        self.assertIn('keep-me', row[field])
                        self.assertNotIn('SECRET_JSON_VALUE', row[field])
                        self.assertNotIn('TAIL', row[field])
                    value = json.dumps(value)[1:-1]

    def test_structured_json_credentials_are_hidden_before_persistence_and_reflect(self):
        value = {'visible': 'KEEP_BEFORE', 'credentials': [
            'owner', 'ARRAY_PASSWORD_FIXTURE', {'nested': ['OBJECT_PASSWORD_FIXTURE', 'escaped " ] }']},
        ], 'passwords': {'current': 'MAP_PASSWORD_FIXTURE'}, 'next': 'KEEP_AFTER'}
        text = json.dumps(value).replace('"passwords"', '"passwor\\u0064s"')
        for layer in range(4):
            with self.subTest(layer=layer), closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.executescript(JOURNAL_SCHEMA)
                db.executescript(OBSERVATION_SCHEMA)
                rows, _ = history_observations([session(('task', text, text))], ['task'])
                _store_observations(db, rows)
                saved = db.execute('SELECT * FROM observations').fetchone()
                evidence = _evidence(saved)
                details = json.loads(saved['details'])
                for field in (saved['excerpt'], details['prompt'], details['answer'],
                              evidence['request'], evidence['answer'], evidence['feedback']):
                    for marker in ('ARRAY_PASSWORD_FIXTURE', 'OBJECT_PASSWORD_FIXTURE', 'MAP_PASSWORD_FIXTURE'):
                        self.assertNotIn(marker, field)
                    self.assertIn('KEEP_BEFORE', field)
                    self.assertIn('KEEP_AFTER', field)
                text = json.dumps(text)[1:-1]

        text = '{"credentials":["head"]xMALFORMED_ARRAY_FIXTURE,"ok":"neighbor"}'
        rows, _ = history_observations([session(('task', text, text))], ['task'])
        self.assertNotIn('MALFORMED_ARRAY_FIXTURE', json.dumps([rows, _evidence(evidence_row(rows[0]))]))
        for text in (
            '{"API Keys":["STRUCTURED_ALIAS_FIXTURE"],"visible":"KEEP_AFTER"}',
            r'{"message":"{\u0022passwords\u0022:[\u0022STRUCTURED_ALIAS_FIXTURE\u0022],'
            r'\u0022visible\u0022:\u0022KEEP_AFTER\u0022}"}',
        ):
            rows, _ = history_observations([session(('task', text, text))], ['task'])
            serialized = json.dumps([rows, _evidence(evidence_row(rows[0]))])
            self.assertNotIn('STRUCTURED_ALIAS_FIXTURE', serialized)
            self.assertIn('KEEP_AFTER', serialized)

        nested = json.dumps({'passwords': ['path\\', '], UNICODE_QUOTE_FIXTURE'], 'visible': 'KEEP_AFTER'})
        text = json.dumps({'message': nested}).replace('\\"', r'\u0022')
        self.assertEqual(json.loads(text), {'message': nested})
        for layer in range(4):
            with self.subTest(unicode_quote_layer=layer), closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.executescript(JOURNAL_SCHEMA)
                db.executescript(OBSERVATION_SCHEMA)
                rows, _ = history_observations([session(('task', text, text))], ['task'])
                _store_observations(db, rows)
                saved = db.execute('SELECT * FROM observations').fetchone()
                evidence = _evidence(saved)
                details = json.loads(saved['details'])
                for field in (saved['excerpt'], details['prompt'], details['answer'],
                              evidence['request'], evidence['answer'], evidence['feedback']):
                    self.assertNotIn('UNICODE_QUOTE_FIXTURE', field)
                    self.assertIn('KEEP_AFTER', field)
                text = json.dumps(text)

    def test_yaml_flow_credentials_are_hidden_before_persistence_and_reflect(self):
        examples = (
            'settings: {credentials: [owner, YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            "settings: {'API Keys': {role: owner, nested: ['quoted ]', YAML_FLOW_FIXTURE]}, visible: KEEP_AFTER}",
            'settings: {passwords: [owner, # fake ] boundary\n  YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            'settings: {credentials: &archive [owner, YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            'settings: {credentials: # context\n  [owner, YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            'settings: {credentials: &archive # context\n  [owner, YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            'settings: [credentials: [owner, YAML_FLOW_FIXTURE], visible: KEEP_AFTER]',
            'settings: {? credentials : [owner, YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            'settings: {&label credentials: [owner, YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            'settings: {!!str credentials: [owner, YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            'settings: {! credentials: [owner, YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            'keyname: &label credentials\nsettings: {*label : [owner, YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            'defaults: &origin [owner, YAML_FLOW_FIXTURE]\nsettings: {credentials: *origin, visible: KEEP_AFTER}',
            'defaults: &origin "YAML_FLOW_FIXTURE"\nsettings: {credentials: *origin, visible: KEEP_AFTER}',
            'defaults: &origin\n  - owner\n  - YAML_FLOW_FIXTURE\nsettings: {credentials: *origin, visible: KEEP_AFTER}',
            'defaults: &origin YAML_FLOW_FIXTURE\nsettings: {credentials: [owner, *origin], visible: KEEP_AFTER}',
            'first: &origin YAML_FLOW_FIXTURE\nsecond: &group [owner, *origin]\n'
            'settings: {credentials: *group, visible: KEEP_AFTER}',
            'defaults: &origin [YAML_FLOW_FIXTURE, *origin]\nsettings: {credentials: *origin, visible: KEEP_AFTER}',
            'Task context\nfirst: &origin {secret: YAML_FLOW_FIXTURE}\n'
            'settings: {credentials: *origin, visible: KEEP_AFTER}',
            'See the configuration.\n~~~yaml\nfirst: &origin [owner, YAML_FLOW_FIXTURE]\n'
            'settings: {credentials: *origin, visible: KEEP_AFTER}\n~~~\nKeep the rest.',
            'first: &origin YAML_FLOW_FIXTURE_FIRST\nsettings: {credentials: *origin}\n'
            'The following is another example.\n'
            'defaults: &origin YAML_FLOW_FIXTURE_SECOND\nsettings: {credentials: [owner, *origin], visible: KEEP_AFTER}',
            'settings: {defaults: &origin YAML_FLOW_FIXTURE_FIRST, credentials: [owner, *origin]}\n'
            'Now consider a second example.\n'
            'defaults: &origin YAML_FLOW_FIXTURE_SECOND\nsettings: {credentials: *origin, visible: KEEP_AFTER}',
            'User asks\n{defaults: &origin [owner, YAML_FLOW_FIXTURE], '
            'settings: {credentials: *origin, visible: KEEP_AFTER}}',
            'User asks\n- &origin [owner, YAML_FLOW_FIXTURE]\n- {credentials: *origin, visible: KEEP_AFTER}',
            'payload: |\n  defaults: &origin [owner, YAML_FLOW_FIXTURE]\n'
            '  settings: {credentials: *origin, visible: KEEP_AFTER}',
            "payload: '{defaults: &origin YAML_FLOW_FIXTURE, credentials: *origin}'\nvisible: KEEP_AFTER",
            'payload: "{defaults: &origin YAML_FLOW_FIXTURE, credentials: *origin}"\nvisible: KEEP_AFTER',
            "payload: '{defaults: &origin ''YAML_FLOW_FIXTURE'', credentials: *origin}'\nvisible: KEEP_AFTER",
            r'payload: "{defaults: &origin \"YAML_FLOW_FIXTURE\", credentials: *origin}"' '\nvisible: KEEP_AFTER',
            r'payload: "{defaults: &origin YAML_FLOW_FIXTURE, \"credentials\": *origin}"' '\nvisible: KEEP_AFTER',
            "payload: '{defaults: &origin YAML_FLOW_FIXTURE, ''credentials'': *origin}'\nvisible: KEEP_AFTER",
            r'payload: "defaults: &origin YAML_FLOW_FIXTURE\ncredentials: *origin"' '\nvisible: KEEP_AFTER',
            '{"credentials": [owner, # fake ], boundary\n  YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            r'settings: {"\x63redentials": [owner, YAML_FLOW_FIXTURE], visible: KEEP_AFTER}',
            '# quoted example: "unfinished\nsettings: {credentials: [owner, "YAML_FLOW_FIXTURE"], visible: KEEP_AFTER}',
            'credentials: [owner, YAML_FLOW_FIXTURE]\nvisible: KEEP_AFTER',
            'payload: |\n  settings: {credentials: [owner, YAML_FLOW_FIXTURE\nvisible: KEEP_AFTER',
        )
        for line_break in ('\n', '\r\n'):
            for example in examples:
                with self.subTest(example=example, line_break=line_break), closing(sqlite3.connect(':memory:')) as db:
                    db.row_factory = sqlite3.Row
                    db.executescript(JOURNAL_SCHEMA)
                    db.executescript(OBSERVATION_SCHEMA)
                    text = example.replace('\n', line_break)
                    rows, _ = history_observations([session(('task', text, text))], ['task'])
                    _store_observations(db, rows)
                    saved = db.execute('SELECT * FROM observations').fetchone()
                    evidence = _evidence(saved)
                    details = json.loads(saved['details'])
                    for field in (saved['excerpt'], details['prompt'], details['answer'],
                                  evidence['request'], evidence['answer'], evidence['feedback']):
                        self.assertNotIn('YAML_FLOW_FIXTURE', field)
                        self.assertIn('visible: KEEP_AFTER', field)

        ordinary = 'keyname: &label roles\nsettings: {*label : [observer, maintainer], visible: KEEP_AFTER}'
        for text in (ordinary, f'Context\n~~~yaml\n{ordinary}\n~~~'):
            rows, _ = history_observations([session(('task', text, text))], ['task'])
            self.assertIn('[observer, maintainer]', _evidence(evidence_row(rows[0]))['request'])

    def test_yaml_flow_redaction_does_not_consume_adjacent_json_fields(self):
        examples = (
            '{"visible":"KEEP_BEFORE, credentials: [owner, YAML_FLOW_FIXTURE]","next":"KEEP_AFTER"}',
            '{"visible":"KEEP_BEFORE","credentials":[\t"YAML_FLOW_FIXTURE"],"next":"KEEP_AFTER"}',
            'visible: &example "KEEP_BEFORE, credentials: [owner, YAML_FLOW_FIXTURE]"\nnext: KEEP_AFTER',
            '{\n\t"visible": "KEEP_BEFORE",\n\t"credentials": [\n\t"YAML_FLOW_FIXTURE"\n\t],\n\t"next": "KEEP_AFTER"\n}',
        )
        for text in (*examples, *(example.replace('\n', '\r\n') for example in examples)):
            with self.subTest(text=text):
                rows, _ = history_observations([session(('task', text, text))], ['task'])
                evidence = _evidence(evidence_row(rows[0]))
                for field in ('request', 'answer', 'feedback'):
                    self.assertNotIn('YAML_FLOW_FIXTURE', evidence[field])
                    self.assertIn('KEEP_BEFORE', evidence[field])
                    self.assertIn('KEEP_AFTER', evidence[field])

    def test_unquoted_yaml_credential_keys_use_normalized_names(self):
        examples = (
            'passwords: YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            'Secret Access Key: YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            'passwords: |\n  YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            '? passwords\n: first YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            '? passwords\n: |\n  YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            '? passwords\n# comment\n: YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            '? passwords\n\n: |\n  YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            '? # declared key\n  passwords\n: YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            '?\n  "passwords"\n: first YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            '?\n  "passwords"\n: |\n  YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            'settings:\n  ?\n    "passwords"\n  : >-\n    YAML_SCALAR_FIXTURE\n  visible: KEEP_AFTER',
            '!!str passwords: |\n  YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            'Secret\u00a0Access\u00a0Key: YAML_SCALAR_FIXTURE\nvisible: KEEP_AFTER',
            'settings: {passwords: YAML_SCALAR_FIXTURE, visible: KEEP_AFTER}',
            'settings: {Secret Access Key: "first, YAML_SCALAR_FIXTURE]", visible: KEEP_AFTER}',
            'settings: {\n  passwords: YAML_SCALAR_FIXTURE,\n  visible: KEEP_AFTER\n}',
            'settings: {\n  passwords: # comment\n  YAML_SCALAR_FIXTURE, visible: KEEP_AFTER\n}',
            'settings: {\n  passwords: YAML_SCALAR_FIXTURE, visible: KEEP_AFTER\n}',
            "settings: {'passwords': YAML_SCALAR_FIXTURE, visible: KEEP_AFTER}",
            "settings: {'password': first YAML_SCALAR_FIXTURE, visible: KEEP_AFTER}",
            'settings: {\n  !!str passwords: YAML_SCALAR_FIXTURE, visible: KEEP_AFTER\n}',
            'settings: {"passwords": YAML_SCALAR_FIXTURE, visible: KEEP_AFTER}',
            'payload: |\n  settings: {passwords: "head"bad\n  YAML_SCALAR_FIXTURE}\nvisible: KEEP_AFTER',
            'payload: |\n  settings: {ordinary: KEEP_BEFORE, passwords: "head"bad\n'
            '  YAML_SCALAR_FIXTURE}\nvisible: KEEP_AFTER',
        )
        for line_break in ('\n', '\r\n'):
            for example in examples:
                with self.subTest(example=example, line_break=line_break), closing(sqlite3.connect(':memory:')) as db:
                    db.row_factory = sqlite3.Row
                    db.executescript(JOURNAL_SCHEMA)
                    db.executescript(OBSERVATION_SCHEMA)
                    text = example.replace('\n', line_break)
                    rows, _ = history_observations([session(('task', text, text))], ['task'])
                    _store_observations(db, rows)
                    saved = db.execute('SELECT * FROM observations').fetchone()
                    evidence = _evidence(saved)
                    details = json.loads(saved['details'])
                    for field in (saved['excerpt'], details['prompt'], details['answer'],
                                  evidence['request'], evidence['answer'], evidence['feedback']):
                        self.assertNotIn('YAML_SCALAR_FIXTURE', field)
                        self.assertIn('visible: KEEP_AFTER', field)

    def test_toml_credentials_are_hidden_before_persistence_and_reflect(self):
        examples = (
            'settings = { credentials = ["owner", "TOML_SECRET_FIXTURE"], visible = "KEEP_AFTER" }',
            'settings = { "API Keys" = { current = "TOML_SECRET_FIXTURE" }, visible = "KEEP_AFTER" }',
            'settings = { credentials.current = ["TOML_SECRET_FIXTURE", "quoted ]"], visible = "KEEP_AFTER" }',
            'settings = { passwords = "first, TOML_SECRET_FIXTURE }", visible = "KEEP_AFTER" }',
            'settings = { "API Keys" = 1122334455, visible = "KEEP_AFTER" }',
            'settings = { "API Keys" = 09:08, visible = "KEEP_AFTER" }',
            'settings = { "API Keys" = 2026-04-05T09:08Z, visible = "KEEP_AFTER" }',
            '[settings.credentials]\ncurrent = ["owner", "TOML_SECRET_FIXTURE"]\n[public]\nvisible = "KEEP_AFTER"',
            '[public]\nexamples = [\n  ["credentials"]\n]\nvisible = "KEEP_AFTER"',
            '[[settings.credentials]]\ncurrent = {old = "TOML_SECRET_FIXTURE"}\n[public]\nvisible = "KEEP_AFTER"',
            '[[passwords]]\ncurrent = "TOML_SECRET_FIXTURE"\n~~~\nvisible = "KEEP_AFTER"',
            'credentials = ["owner", # fake ] boundary\n  "TOML_SECRET_FIXTURE"]\nvisible = "KEEP_AFTER"',
            "credentials = ['''first ]\nTOML_SECRET_FIXTURE''', 'last']\nvisible = \"KEEP_AFTER\"",
            'payload: |\n  settings = { credentials = ["owner", "TOML_SECRET_FIXTURE"\nvisible = "KEEP_AFTER"',
        )
        for line_break in ('\n', '\r\n'):
            for example in examples:
                with self.subTest(example=example, line_break=line_break), closing(sqlite3.connect(':memory:')) as db:
                    db.row_factory = sqlite3.Row
                    db.executescript(JOURNAL_SCHEMA)
                    db.executescript(OBSERVATION_SCHEMA)
                    text = example.replace('\n', line_break)
                    rows, _ = history_observations([session(('task', text, text))], ['task'])
                    _store_observations(db, rows)
                    saved = db.execute('SELECT * FROM observations').fetchone()
                    evidence = _evidence(saved)
                    details = json.loads(saved['details'])
                    for field in (saved['excerpt'], details['prompt'], details['answer'],
                                  evidence['request'], evidence['answer'], evidence['feedback']):
                        self.assertNotIn('TOML_SECRET_FIXTURE', field)
                        self.assertNotIn('1122334455', field)
                        self.assertNotIn('09:08', field)
                        self.assertIn('visible = "KEEP_AFTER"', field)

    def test_encoded_yaml_aliases_keep_unrelated_values_readable(self):
        examples = (
            "'{defaults: &origin YAML_FLOW_FIXTURE, credentials: *origin, safe: KEEP_INNER}'",
            '"{defaults: &origin YAML_FLOW_FIXTURE, credentials: *origin, safe: KEEP_INNER}"',
            "'{defaults: &origin ''YAML_FLOW_FIXTURE'', credentials: *origin, safe: KEEP_INNER}'",
            r'"{defaults: &origin \"YAML_FLOW_FIXTURE\", credentials: *origin, safe: KEEP_INNER}"',
            r'"{defaults: &origin YAML_FLOW_FIXTURE, \"credentials\": *origin, safe: KEEP_INNER}"',
            "'{defaults: &origin YAML_FLOW_FIXTURE, ''credentials'': *origin, safe: KEEP_INNER}'",
            r'"defaults: &origin YAML_FLOW_FIXTURE\ncredentials: *origin\nsafe: KEEP_INNER"',
            r'"{defaults: \u0026origin YAML_FLOW_FIXTURE, credentials: *origin, safe: KEEP_INNER}"',
            r'"{defaults: \x26origin YAML_FLOW_FIXTURE, credentials: \x2Aorigin, safe: KEEP_INNER}"',
            r'"{defaults: \u0026\u006frigin YAML_FLOW_FIXTURE, credentials: \u002a\u006frigin, safe: KEEP_INNER}"',
            r'"{defaults: &\u006frigin YAML_FLOW_FIXTURE, credentials: *\u006frigin, safe: KEEP_INNER🌱}"',
            r'"{defaults: &origin YAML_FLOW_FIXTURE, \"credentials\": *origin, safe: KEEP_INNER🌱}"',
        )
        for line_break in ('\n', '\r\n'):
            for value in examples:
                with self.subTest(value=value, line_break=line_break), closing(sqlite3.connect(':memory:')) as db:
                    db.row_factory = sqlite3.Row
                    db.executescript(JOURNAL_SCHEMA)
                    db.executescript(OBSERVATION_SCHEMA)
                    text = f'payload: {value}{line_break}visible: KEEP_AFTER'
                    expected = yaml.safe_load(yaml.safe_load(text)['payload'])['safe']
                    rows, _ = history_observations([session(('task', text, text))], ['task'])
                    _store_observations(db, rows)
                    saved = db.execute('SELECT * FROM observations').fetchone()
                    evidence = _evidence(saved)
                    details = json.loads(saved['details'])
                    for field in (saved['excerpt'], details['prompt'], details['answer'],
                                  evidence['request'], evidence['answer'], evidence['feedback']):
                        self.assertNotIn('YAML_FLOW_FIXTURE', field)
                        outer = yaml.safe_load(field)
                        self.assertEqual('KEEP_AFTER', outer['visible'])
                        self.assertEqual(expected, yaml.safe_load(outer['payload'])['safe'])

    def test_json_credential_aliases_also_hide_scalar_values(self):
        text = json.dumps({
            'visible': 'KEEP_BEFORE',
            'Secret Access Key': 'SCALAR_ALIAS_FIXTURE',
            'passwords': 'PLURAL_PASSWORD_FIXTURE',
            'API Keys': 5192398439024,
            'next': 'KEEP_AFTER',
        }).replace('Secret Access Key', r'Secret\u0020Access\u0020Key')
        for layer in range(4):
            with self.subTest(layer=layer), closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.executescript(JOURNAL_SCHEMA)
                db.executescript(OBSERVATION_SCHEMA)
                rows, _ = history_observations([session(('task', text, text))], ['task'])
                _store_observations(db, rows)
                saved = db.execute('SELECT * FROM observations').fetchone()
                evidence = _evidence(saved)
                details = json.loads(saved['details'])
                for field in (saved['excerpt'], details['prompt'], details['answer'],
                              evidence['request'], evidence['answer'], evidence['feedback']):
                    for marker in ('SCALAR_ALIAS_FIXTURE', 'PLURAL_PASSWORD_FIXTURE', '5192398439024'):
                        self.assertNotIn(marker, field)
                    self.assertIn('KEEP_BEFORE', field)
                    self.assertIn('KEEP_AFTER', field)
                text = json.dumps(text)[1:-1]

        fragment = '"API Keys": "SCALAR_ALIAS_FIXTURE", "next": "KEEP_AFTER"'
        rows, _ = history_observations([session(('task', fragment, fragment))], ['task'])
        evidence = _evidence(evidence_row(rows[0]))
        for field in ('request', 'answer', 'feedback'):
            self.assertNotIn('SCALAR_ALIAS_FIXTURE', evidence[field])
            self.assertIn('KEEP_AFTER', evidence[field])

    def test_malformed_json_scalars_are_not_treated_as_yaml(self):
        for text in (
            '"visible": "KEEP_BEFORE", "API Keys": "MALFORMED_SCALAR_FIXTURE',
            '"API Keys": "head\nMALFORMED_SCALAR_FIXTURE',
            '"visible": "KEEP_BEFORE",\r\n"API Keys": "head\r\nMALFORMED_SCALAR_FIXTURE',
            '{\n  "visible": "KEEP_BEFORE",\n  "passwords": "head\nMALFORMED_SCALAR_FIXTURE\n}',
            'Literal " in a note.\n{\n  "passwords": "head\nMALFORMED_SCALAR_FIXTURE\n}',
            '{\r\n  "passwords": "head"bad\r\nMALFORMED_SCALAR_FIXTURE\r\n}',
            '{\n  "passwords": "head"\nMALFORMED_SCALAR_FIXTURE\n}',
            'Payload: {\n  "passwords": "head"\nMALFORMED_SCALAR_FIXTURE\n}',
            'Sample output:\n  {\n"passwords": "head"\nMALFORMED_SCALAR_FIXTURE\n}',
            'Payload:\r\n    {\r\n  "passwords": "head"#debug\r\nMALFORMED_SCALAR_FIXTURE\r\n}',
            '[ {\r\n  "passwords": "head"\r\nMALFORMED_SCALAR_FIXTURE\r\n}]',
            '{\n  "passwords": "head" # debug\nMALFORMED_SCALAR_FIXTURE\n}',
            '{\r\n  "passwords": |\r\n    head\r\nMALFORMED_SCALAR_FIXTURE\r\n}',
        ):
            with self.subTest(text=text):
                rows, _ = history_observations([session(('task', text, text))], ['task'])
                self.assertNotIn(
                    'MALFORMED_SCALAR_FIXTURE', json.dumps([rows, _evidence(evidence_row(rows[0]))]))

    def test_malformed_json_inside_a_yaml_scalar_keeps_the_next_field(self):
        source = (
            'payload: |\n'
            '  {"visible": "KEEP_BEFORE",\n'
            '    "passwords": "head"\n'
            '  MALFORMED_SCALAR_FIXTURE\n'
            '  }\n'
            'region: "KEEP_AFTER"'
        )
        inline = source.replace('  {"visible": "KEEP_BEFORE",\n    "passwords"',
                                '  {"visible": "KEEP_BEFORE", "passwords"')
        array = inline.replace('"head"', '["head",')
        mapping = inline.replace('"head"', '{"current": "head",')
        following_delimiter = tuple(
            text.replace('  }\nregion: "KEEP_AFTER"', f'region: KEEP_AFTER{delimiter}')
            for text, delimiter in ((inline.replace('"head"', '"head'), '"'), (array, ']'), (mapping, '}'))
        )
        texts = (source, inline, array, mapping, *following_delimiter)
        for text in (*texts, *(text.replace('\n', '\r\n') for text in texts)):
            with self.subTest(text=text), closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.executescript(JOURNAL_SCHEMA)
                db.executescript(OBSERVATION_SCHEMA)
                rows, _ = history_observations([session(('task', text, text))], ['task'])
                _store_observations(db, rows)
                saved = db.execute('SELECT * FROM observations').fetchone()
                evidence = _evidence(saved)
                details = json.loads(saved['details'])
                for field in (saved['excerpt'], details['prompt'], details['answer'],
                              evidence['request'], evidence['answer'], evidence['feedback']):
                    self.assertNotIn('MALFORMED_SCALAR_FIXTURE', field)
                    self.assertIn('KEEP_BEFORE', field)
                    self.assertIn('\nregion: ', field)
                    self.assertIn('KEEP_AFTER', field)

    def test_quoted_yaml_credential_preserves_sibling_fields(self):
        single_line = "visible: 'KEEP_BEFORE with the JSON example { \"name\":'"
        multiline = "visible: 'KEEP_BEFORE\n  { \"name\":'"
        block = 'visible: |\n  KEEP_BEFORE\n  { "name":'
        for preceding, key, value in (
            (single_line, '"password"', '"YAML_PASSWORD_FIXTURE"'),
            (single_line, '"password"', '"YAML_PASSWORD_FIXTURE" # config comment'),
            (single_line, '"password"', '"first line\n  YAML_PASSWORD_FIXTURE"'),
            (single_line, '"password"', 'YAML_PASSWORD_FIXTURE'),
            (single_line, '"password"', '|\n  YAML_PASSWORD_FIXTURE'),
            (single_line, '"passwords"', '|\n  YAML_PASSWORD_FIXTURE'),
            (single_line, "'API Keys'", '|\n  YAML_PASSWORD_FIXTURE'),
            (multiline, '"API Keys"', '|-\n  YAML_PASSWORD_FIXTURE'),
            (block, '"API Keys"', '|2- # credential\n  YAML_PASSWORD_FIXTURE'),
        ):
            with self.subTest(preceding=preceding, key=key, value=value), closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.executescript(JOURNAL_SCHEMA)
                db.executescript(OBSERVATION_SCHEMA)
                text = f'{preceding}\nnotes: Details,\n{key}: {value}\nregion: "KEEP_AFTER"'
                rows, _ = history_observations([session(('task', text, text))], ['task'])
                _store_observations(db, rows)
                saved = db.execute('SELECT * FROM observations').fetchone()
                evidence = _evidence(saved)
                details = json.loads(saved['details'])
                for field in (saved['excerpt'], details['prompt'], details['answer'],
                              evidence['request'], evidence['answer'], evidence['feedback']):
                    self.assertNotIn('YAML_PASSWORD_FIXTURE', field)
                    self.assertIn('KEEP_BEFORE', field)
                    self.assertIn('KEEP_AFTER', field)

    def test_aws_configure_preserves_nonsensitive_values_and_profile(self):
        text = ('aws configure set region us-west-2; '
                'aws configure set aws_secret_access_key AWS_SECRET_FIXTURE --profile example')
        rows, _ = history_observations([session(('task', text, text))], ['task'])
        evidence = _evidence(evidence_row(rows[0]))
        for field in ('request', 'answer', 'feedback'):
            self.assertIn('aws configure set region us-west-2', evidence[field])
            self.assertIn('aws_secret_access_key [redacted] --profile example', evidence[field])
            self.assertNotIn('AWS_SECRET_FIXTURE', evidence[field])

    def test_mysql_password_redaction_preserves_port_database_and_prompt(self):
        text = 'mysql -upeter -P 3306 -pMYSQL_FIXTURE primary_db; mysql -p secondary_db; mysqldump -rprod.sql'
        rows, _ = history_observations([session(('task', text, text))], ['task'])
        evidence = _evidence(evidence_row(rows[0]))
        for field in ('request', 'answer', 'feedback'):
            self.assertIn('mysql -upeter -P 3306 -p[redacted] primary_db', evidence[field])
            self.assertIn('mysql -p secondary_db', evidence[field])
            self.assertIn('mysqldump -rprod.sql', evidence[field])
            self.assertNotIn('MYSQL_FIXTURE', evidence[field])

    def test_sqlcmd_passwords_are_hidden_before_persistence_and_reflect(self):
        controls = "sqlcmd -p1 -Q '-P is query text'; other-sqlcmd -P KEEP_OTHER; KEEP_AFTER=visible"
        fixtures = (
            'sqlcmd -S localhost -U owner -P SQLCMD_SECRET_FIXTURE -d sample',
            r'"C:\Program Files\SQLCMD.EXE" -U owner "-P" "SQLCMD_SECRET_FIXTURE with spaces"',
            "sqlcmd.exe -PSQLCMD_SECRET_FIXTURE -z 'SQLCMD_NEW_FIXTURE with spaces'",
            'sqlcmd -P=SQLCMD_SECRET_FIXTURE -Z=SQLCMD_NEW_FIXTURE',
            'sqlcmd -S "$(printf local)" -P "$(printf SQLCMD_SECRET_FIXTURE)"',
            'sqlcmd -S $(\n  printf local\n) -P SQLCMD_SECRET_FIXTURE',
            'sqlcmd&>output.log -P SQLCMD_SECRET_FIXTURE',
            "SQLCMDPASSWORD='SQLCMD_SECRET_FIXTURE with spaces' sqlcmd -U owner",
            'set "OSQLPASSWORD=SQLCMD_SECRET_FIXTURE with spaces"',
            'SET SQLCMDPASSWORD=first SQLCMD_SECRET_FIXTURE third',
            '@SET SQLCMDPASSWORD=first SQLCMD_SECRET_FIXTURE & echo KEEP_ON_LINE',
            'IF DEFINED RUNMODE SET SQLCMDPASSWORD=first SQLCMD_SECRET_FIXTURE & echo KEEP_ON_LINE',
            r'SQLCMDPASSWORD=first\ SQLCMD_SECRET_FIXTURE sqlcmd -d sample',
            'SQLCMDPASSWORD=first"SQLCMD_SECRET_FIXTURE" sqlcmd -d sample',
            'set SQLCMDPASSWORD=first^&SQLCMD_SECRET_FIXTURE',
            'set SQLCMDPASSWORD="first & SQLCMD_SECRET_FIXTURE',
            'set SQLCMDPASSWORD=first^\r\n SQLCMD_SECRET_FIXTURE & echo KEEP_ON_LINE',
            'SQLCMD.EXE -S localhost ^\r\n -P SQLCMD_SECRET_FIXTURE -d sample',
            'sqlcmd -S localhost `\n -P SQLCMD_SECRET_FIXTURE -d sample',
            'sqlcmd -P `\r\n SQLCMD_SECRET_FIXTURE -d sample',
            'sqlcmd -PSQLCMD_SECRET_^\r\nFIXTURE -d sample',
            'sqlcmd.exe -P first^&SQLCMD_SECRET_FIXTURE -d sample',
            'sqlcmd.exe ^-P SQLCMD_SECRET_FIXTURE -d sample',
            'sqlcmd -P first`&SQLCMD_SECRET_FIXTURE -d sample',
            'sqlcmd --% -P first;SQLCMD_SECRET_FIXTURE -d sample',
            'sqlcmd -P --% first;SQLCMD_SECRET_FIXTURE -d sample | echo KEEP_ON_LINE',
            'sqlcmd -d --% sample -P first;SQLCMD_SECRET_FIXTURE',
            'sqlcmd -P "--%" -P SQLCMD_SECRET_FIXTURE -d sample',
            "sqlcmd -d '-P' --% -P first;SQLCMD_SECRET_FIXTURE -d sample",
            'sqlcmd --% -P "first| SQLCMD_SECRET_FIXTURE" -d sample',
            'sqlcmd --% -P SQLCMD_SECRET_FIXTURE | echo KEEP_ON_LINE',
            '''sqlcmd -Q "SELECT 'SET SQLCMDPASSWORD=SQLCMD_SECRET_FIXTURE'" -d sample; echo KEEP_ON_LINE''',
        )
        for sample in fixtures:
            with self.subTest(sample=sample), closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.executescript(JOURNAL_SCHEMA)
                db.executescript(OBSERVATION_SCHEMA)
                text = sample + '\n' + controls
                rows, _ = history_observations([session(('task', text, text))], ['task'])
                _store_observations(db, rows)
                saved = db.execute('SELECT * FROM observations').fetchone()
                evidence = _evidence(saved)
                details = json.loads(saved['details'])
                for field in (saved['excerpt'], details['prompt'], details['answer'],
                              evidence['request'], evidence['answer'], evidence['feedback']):
                    self.assertNotIn('SQLCMD_SECRET_FIXTURE', field)
                    self.assertNotIn('SQLCMD_SECRET_', field)
                    self.assertNotIn('FIXTURE -d', field)
                    self.assertNotIn('SQLCMD_NEW_FIXTURE', field)
                    self.assertIn(controls, field)
                    if '-d sample' in sample:
                        self.assertIn('-d sample', field)
                    if 'KEEP_ON_LINE' in sample:
                        self.assertIn('echo KEEP_ON_LINE', field)

    def test_redis_passwords_are_hidden_before_persistence_and_reflect(self):
        plain = 'redis-cli --raw -p 6379 GET redis-cli:AUTH; printf info | redis-cli -x SET sample:key'
        user = f'redis-cli -a REDIS_USER_FIXTURE PING; {plain}'
        assistant = 'redis-cli -p 6380 AUTH default REDIS_ASSISTANT_FIXTURE # check the connection'
        rows, _ = history_observations([session(('task', user, assistant))], ['task'])
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript(JOURNAL_SCHEMA)
            db.executescript(OBSERVATION_SCHEMA)
            _store_observations(db, rows)
            saved = db.execute('SELECT * FROM observations').fetchone()
            evidence = _evidence(saved)
            combined = json.dumps([dict(saved), evidence])
            for marker in ('REDIS_USER_FIXTURE', 'REDIS_ASSISTANT_FIXTURE'):
                self.assertNotIn(marker, combined)
            self.assertIn(plain, evidence['request'])
            self.assertIn('AUTH default [redacted] # check the connection', evidence['answer'])

    def test_redis_interactive_auth_in_stdin_heredocs_is_hidden_before_persistence(self):
        user = ('Keep user before REDIS_KEEP_USER_BEFORE.\n'
                "redis-cli <<'REDIS_AUTH_EOF'\n"
                'AUTH default REDIS_INTERACTIVE_USER_FIXTURE\n'
                'PING REDIS_KEEP_USER_BODY\n'
                'REDIS_AUTH_EOF\n'
                'KEEP_USER_AFTER=REDIS_KEEP_USER_AFTER')
        assistant = ('Keep assistant before REDIS_KEEP_ASSISTANT_BEFORE.\r\n'
                     "redis-cli <<- 'REDIS_HELLO_EOF'\r\n"
                     '\tHELLO 3 AUTH default REDIS_INTERACTIVE_ASSISTANT_FIXTURE\r\n'
                     '\tPING REDIS_KEEP_ASSISTANT_BODY\r\n'
                     '\tREDIS_HELLO_EOF\r\n'
                     'KEEP_ASSISTANT_AFTER=REDIS_KEEP_ASSISTANT_AFTER')
        rows, _ = history_observations([session(('task', user, assistant))], ['task'])
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript(JOURNAL_SCHEMA)
            db.executescript(OBSERVATION_SCHEMA)
            _store_observations(db, rows)
            saved = db.execute('SELECT * FROM observations').fetchone()
            evidence = _evidence(saved)
            combined = json.dumps([dict(saved), evidence])
            for marker in ('REDIS_INTERACTIVE_USER_FIXTURE', 'REDIS_INTERACTIVE_ASSISTANT_FIXTURE'):
                self.assertNotIn(marker, combined)
            for marker in ('REDIS_KEEP_USER_BEFORE', 'REDIS_KEEP_USER_BODY', 'REDIS_KEEP_USER_AFTER',
                           'REDIS_KEEP_ASSISTANT_BEFORE', 'REDIS_KEEP_ASSISTANT_BODY',
                           'REDIS_KEEP_ASSISTANT_AFTER'):
                self.assertIn(marker, combined)

    def test_redis_x_auth_quoted_heredoc_uses_physical_delimiter_and_preserves_adjacent_field(self):
        text = ("Keep before REDIS_KEEP_BEFORE.\r\n"
                "redis-cli -x AUTH <<- 'REDIS_EOF'\r\n"
                '\tREDIS_\\\r\n'
                'EOF\r\n'
                '\tREDIS_X_AUTH_HEREDOC_FIXTURE\r\n'
                '\tREDIS_EOF\r\n'
                'KEEP_FIELD=REDIS_ADJACENT_FIELD_FIXTURE')
        answer = 'Keep assistant field REDIS_KEEP_ASSISTANT_FIELD.'
        rows, _ = history_observations([session(('task', text, answer))], ['task'])
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript(JOURNAL_SCHEMA)
            db.executescript(OBSERVATION_SCHEMA)
            _store_observations(db, rows)
            saved = db.execute('SELECT * FROM observations').fetchone()
            evidence = _evidence(saved)
            combined = json.dumps([dict(saved), evidence])
            self.assertNotIn('REDIS_X_AUTH_HEREDOC_FIXTURE', combined)
            details = json.loads(saved['details'])
            for field in (details['prompt'], saved['excerpt'], evidence['request'], evidence['feedback']):
                self.assertIn('REDIS_KEEP_BEFORE', field)
                self.assertIn('KEEP_FIELD=REDIS_ADJACENT_FIELD_FIXTURE', field)
            for field in (details['answer'], evidence['answer']):
                self.assertIn('REDIS_KEEP_ASSISTANT_FIELD', field)

    def test_redis_stdin_heredoc_shell_boundaries(self):
        fixtures = (
            "<<'EOF' redis-cli\nAUTH REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible",
            "<<'EOF' redis-cli&\nAUTH REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible",
            "redis-cli <<'EOF' # note \\\nAUTH REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible",
            "redis-cli <<EOF; # note \\\nAUTH REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible",
            "redis-cli -x AUTH <\\\n<'EOF'\nREDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible",
            "redis-cli <<EOF\nPING literal\\\\\nAUTH REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible",
            "redis-cli <<'EOF'\nHELLO 3 AUTH 'user\\'name' REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible",
            "redis-cli <<'EOF'\n\fAUTH REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible",
            "redis-cli <<'EOF'\n1 AUTH REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible",
            "redis-cli <<'EOF'\n1 HELLO \v3 AUTH default REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible",
            'redis-cli <<\'EOF\'\n" 1" AUTH REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible',
            'redis-cli <<\'EOF\'\n"\\t1" HELLO 3 AUTH default REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible',
            'redis-cli <<EOF\n"\\\\x41UTH" REDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible',
            "redis-cli -x AUTH <<EOF\nREDIS_PASSWORD_FIXTURE\\\\\nEOF\nKEEP_AFTER=visible",
            "printf '<<FAKE'; redis-cli -x AUTH <<EOF\nREDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible",
        )
        for fixture in fixtures:
            for newline in ('\n', '\r\n'):
                with self.subTest(fixture=fixture, newline=newline):
                    text = fixture.replace('\n', newline)
                    rows, _ = history_observations([session(('task', text, text))], ['task'])
                    serialized = json.dumps([rows, _evidence(evidence_row(rows[0]))])
                    self.assertNotIn('REDIS_PASSWORD_FIXTURE', serialized)
                    self.assertIn('KEEP_AFTER=visible', serialized)

        text = ('cat <<NOT_REDIS; redis-cli -x AUTH <<EOF\n'
                'KEEP_OTHER_BODY=visible\nNOT_REDIS\nREDIS_PASSWORD_FIXTURE\nEOF\nKEEP_AFTER=visible')
        rows, _ = history_observations([session(('task', text, text))], ['task'])
        evidence = _evidence(evidence_row(rows[0]))
        for field in ('request', 'answer', 'feedback'):
            self.assertNotIn('REDIS_PASSWORD_FIXTURE', evidence[field])
            self.assertIn('KEEP_OTHER_BODY=visible', evidence[field])
            self.assertIn('KEEP_AFTER=visible', evidence[field])

    def test_registry_login_passwords_are_hidden_before_persistence_and_reflect(self):
        fixtures = (
            'docker login -u owner -p DOCKER_AUTH_FIXTURE registry.example',
            'docker login -uowner -pDOCKER_AUTH_FIXTURE registry.example',
            'docker login -u owner -p=DOCKER_AUTH_FIXTURE registry.example',
            'docker&>result.log login -p DOCKER_AUTH_FIXTURE registry.example',
            "docker --context local login '-p' 'DOCKER_AUTH_FIXTURE with spaces' registry.example",
            'docker login --password=DOCKER_AUTH_FIXTURE registry.example',
            'docker login -p prefix$(printf %s DOCKER_AUTH_FIXTURE)',
            'docker --context $(printf local) login -p DOCKER_AUTH_FIXTURE',
            'docker "--context=$(printf local)" login -p DOCKER_AUTH_FIXTURE',
            'docker ${ACTION:-login} -p DOCKER_AUTH_FIXTURE',
            'printf %s DOCKER_AUTH_FIXTURE | docker "${ACTION:-login}" --password-stdin registry.example',
            'docker $(printf %s login) -p DOCKER_AUTH_FIXTURE',
            'docker login --password-stdin=true <<< DOCKER_AUTH_FIXTURE registry.example',
            'docker login -p - <<< DOCKER_AUTH_FIXTURE registry.example',
            '<<<DOCKER_AUTH_FIXTURE docker login --password-stdin registry.example',
            'printf %s DOCKER_AUTH_FIXTURE | docker login --password-stdin registry.example',
            'printf %s DOCKER_AUTH_FIXTURE | docker login -u $(printf owner) --password-stdin registry.example',
            "printf %s DOCKER_AUTH_FIXTURE | docker login -u $(printf owner) --password-stdin='true' registry.example",
            'printf %s DOCKER_AUTH_FIXTURE | docker login -u $(printf owner) -p- registry.example',
            'printf %s DOCKER_AUTH_FIXTURE | docker --context $(printf local) login --password - registry.example',
            'docker --context $(\n  printf local\n) login -p DOCKER_AUTH_FIXTURE registry.example',
            'printf %s DOCKER_AUTH_FIXTURE | docker --context $(\n  printf local\n) login --password-stdin',
            "docker login --password-stdin <<'END' registry.example\nDOCKER_AUTH_FIXTURE\nEND\nKEEP_AFTER=visible",
            'podman login -u owner -p DOCKER_AUTH_FIXTURE registry.example',
            'podman --connection remote login -uowner -vpDOCKER_AUTH_FIXTURE registry.example',
            'podman --cgroup-manager systemd --events-backend file login -u owner -p DOCKER_AUTH_FIXTURE',
            'printf %s DOCKER_AUTH_FIXTURE | podman --runtime crun --out output.log login --password-stdin',
            "podman-remote login --authfile local.json --password='DOCKER_AUTH_FIXTURE' registry.example",
            'printf %s DOCKER_AUTH_FIXTURE | podman login -u owner registry.example',
            "podman login --password-stdin <<'END' registry.example\nDOCKER_AUTH_FIXTURE\nEND\nKEEP_AFTER=visible",
        )
        for text in fixtures:
            with self.subTest(text=text), closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.executescript(JOURNAL_SCHEMA)
                db.executescript(OBSERVATION_SCHEMA)
                rows, _ = history_observations([session(('task', text, text))], ['task'])
                _store_observations(db, rows)
                saved = db.execute('SELECT * FROM observations').fetchone()
                serialized = json.dumps([dict(saved), _evidence(saved)])
                self.assertNotIn('DOCKER_AUTH_FIXTURE', serialized)
        text = ('docker run -p 8080:80 fixture; docker -D login registry.example -pDOCKER_AUTH_FIXTURE; '
                'KEEP_AFTER=visible')
        rows, _ = history_observations([session(('task', text, text))], ['task'])
        evidence = _evidence(evidence_row(rows[0]))
        for field in ('request', 'answer', 'feedback'):
            self.assertIn('docker run -p 8080:80 fixture', evidence[field])
            self.assertIn('registry.example', evidence[field])
            self.assertIn('KEEP_AFTER=visible', evidence[field])
            self.assertNotIn('DOCKER_AUTH_FIXTURE', evidence[field])

        text = 'docker --context $(docker context show) run -p 8080:80 fixture\nKEEP=neighbor\nCheck the login sample.'
        rows, _ = history_observations([session(('task', text, text))], ['task'])
        evidence = _evidence(evidence_row(rows[0]))
        for field in ('request', 'answer', 'feedback'):
            self.assertIn('run -p 8080:80 fixture\nKEEP=neighbor', evidence[field])
        text = "docker --context $(docker context show) run -p 8080:80 fixture; printf '%s' login; KEEP=neighbor"
        rows, _ = history_observations([session(('task', text, text))], ['task'])
        evidence = _evidence(evidence_row(rows[0]))
        for field in ('request', 'answer', 'feedback'):
            self.assertIn('run -p 8080:80 fixture', evidence[field])
            self.assertIn('KEEP=neighbor', evidence[field])

        text = ('docker --context $(printf %s login) run --name login -p 8080:80 fixture; '
                'printf %s DOCKER_AUTH_FIXTURE | docker login -u $(printf owner) --password-stdin; '
                'docker run -p 8081:81 fixture\nKEEP=neighbor')
        rows, _ = history_observations([session(('task', text, text))], ['task'])
        evidence = _evidence(evidence_row(rows[0]))
        for field in ('request', 'answer', 'feedback'):
            self.assertIn('run --name login -p 8080:80 fixture', evidence[field])
            self.assertIn('docker run -p 8081:81 fixture\nKEEP=neighbor', evidence[field])
            self.assertNotIn('DOCKER_AUTH_FIXTURE', evidence[field])
        text = ('podman --connection $(printf remote) run -p 8080:80 fixture; '
                'printf visible | podman login --get-login registry.example')
        rows, _ = history_observations([session(('task', text, text))], ['task'])
        evidence = _evidence(evidence_row(rows[0]))
        for field in ('request', 'answer', 'feedback'):
            self.assertIn('run -p 8080:80 fixture', evidence[field])
            self.assertIn('printf visible | podman login --get-login', evidence[field])

    def test_reimport_resumes_pending_queue_without_duplicate_observations(self):
        rows, _ = history_observations([session((
            'rule', 'Remember this rule: For future sessions, always preserve owner labels in meeting action lists.',
            'Understood.'))])
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(JOURNAL_SCHEMA)
        db.executescript(OBSERVATION_SCHEMA)
        inserted, queued = _store_observations(db, rows)
        self.assertEqual(inserted, 1)
        self.assertEqual(len(queued), 1)
        self.assertEqual(_store_observations(db, rows), (0, queued))
        self.assertEqual(db.execute('SELECT COUNT(*) FROM observations').fetchone()[0], 1)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0], 1)
        db.execute("UPDATE after_turn_queue SET status='done'")
        self.assertEqual(_store_observations(db, rows), (0, []))

    def test_selected_feedback_is_not_reimported_when_live_capture_already_saved_it(self):
        prompt = 'Make an action list for this meeting.'
        answer = 'The action list includes the owner and deadline of each decision.'
        for kind, feedback in (('success', 'Confirmed: the action list preserves owner labels.'),
                               ('failure', 'Confirmed: the list is incorrect and omits the owner labels.')):
            with self.subTest(kind=kind), closing(sqlite3.connect(':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.executescript(JOURNAL_SCHEMA)
                db.executescript(OBSERVATION_SCHEMA)
                db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                           "VALUES('codex','session-1','task','assistant',?)",
                           (json.dumps({'meeting-actions': 'current-version'}),))
                db.execute("INSERT INTO observed_turns VALUES ('codex','session-1','task',?,?)", (prompt, answer))
                save_feedback(db, 'codex', 'session-1', 'review', 'task', feedback, kind, reflect=True)
                live = db.execute('SELECT * FROM observations').fetchall()
                self.assertEqual([row['kind'] for row in live], [kind])
                enqueue_observations(db, live)
                queued = db.execute('SELECT * FROM after_turn_queue').fetchall()
                data = [session(('task', prompt, answer), ('review', feedback, 'Understood.'))]
                rows, _ = history_observations(data, ['review'])
                self.assertEqual(len(rows), 1)
                self.assertEqual(_store_observations(db, rows), (0, []))
                self.assertEqual(db.execute('SELECT * FROM observations').fetchall(), live)
                self.assertEqual(db.execute('SELECT * FROM after_turn_queue').fetchall(), queued)

    def test_reimport_refreshes_only_holdout_proof_for_unchanged_pending_and_done_sources(self):
        source = [session((
            'rule', 'Remember this rule: For future sessions, always preserve owner labels in meeting action lists.',
            'Understood.'))]
        old_holdout = [{'id': 'case-old', 'prompt': 'Review the prior independent report.'}]
        new_holdout = [{'id': 'case-new', 'prompt': 'Count the unrelated archived entries.'}]
        completed_holdout = [{'id': 'case-later', 'prompt': 'Format a separate sample worksheet.'}]
        rows, _ = history_observations(source, holdout=old_holdout)
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(JOURNAL_SCHEMA)
        db.executescript(OBSERVATION_SCHEMA)

        inserted, queued = _store_observations(db, rows)
        self.assertEqual((inserted, len(queued)), (1, 1))
        original = db.execute('SELECT * FROM observations').fetchone()
        original_details = json.loads(original['details'])
        new_rows, _ = history_observations(source, holdout=new_holdout)
        self.assertEqual(new_rows[0]['excerpt'], original['excerpt'])
        self.assertEqual(new_rows[0]['details']['history_prompt_keys'],
                         original_details['history_prompt_keys'])

        self.assertEqual(_store_observations(db, new_rows), (0, queued))
        refreshed = db.execute('SELECT * FROM observations').fetchone()
        refreshed_details = json.loads(refreshed['details'])
        expected = dict(original_details)
        expected['history_holdout'] = new_rows[0]['details']['history_holdout']
        self.assertEqual(refreshed_details, expected)
        self.assertEqual((refreshed['id'], refreshed['witness'], refreshed['excerpt']),
                         (original['id'], original['witness'], original['excerpt']))
        self.assertEqual(db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0], 1)

        db.execute("UPDATE after_turn_queue SET status='done'")
        later_rows, _ = history_observations(source, holdout=completed_holdout)
        self.assertEqual(_store_observations(db, later_rows), (0, []))
        final_details = json.loads(db.execute('SELECT details FROM observations').fetchone()[0])
        self.assertEqual(final_details['history_holdout'], later_rows[0]['details']['history_holdout'])
        self.assertEqual(db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0], 1)

    def test_reimport_does_not_refresh_proof_when_source_or_native_witness_differs(self):
        holdout = [{'id': 'case-old', 'prompt': 'Review the prior independent report.'}]
        changed_holdout = [{'id': 'case-new', 'prompt': 'Count the unrelated archived entries.'}]
        source = [session((
            'rule', 'Remember this rule: For future sessions, always preserve owner labels in meeting action lists.',
            'Understood.'))]
        original_rows, _ = history_observations(source, holdout=holdout)
        changed_source, _ = history_observations([session((
            'rule', 'Remember this rule: For future sessions, always preserve owner labels in weekly meeting action lists.',
            'Understood.'))], holdout=changed_holdout)

        for mismatch in ('source', 'witness'):
            with self.subTest(mismatch=mismatch):
                db = sqlite3.connect(':memory:')
                db.row_factory = sqlite3.Row
                db.executescript(JOURNAL_SCHEMA)
                db.executescript(OBSERVATION_SCHEMA)
                _store_observations(db, original_rows)
                before = db.execute('SELECT * FROM observations').fetchone()
                if mismatch == 'witness':
                    db.execute("UPDATE observations SET witness='not-the-native-witness'")
                    before = db.execute('SELECT * FROM observations').fetchone()
                    incoming = history_observations(source, holdout=changed_holdout)[0]
                else:
                    incoming = changed_source

                self.assertEqual(_store_observations(db, incoming), (0, []))
                after = db.execute('SELECT * FROM observations').fetchone()
                self.assertEqual((after['id'], after['witness'], after['excerpt'], after['details']),
                                 (before['id'], before['witness'], before['excerpt'], before['details']))
                db.close()

    def test_replay_refreshes_checked_exclusion_bindings_and_preserves_them_without_recheck(self):
        source = [session((
            'rule', 'Remember this rule: For future sessions, always preserve owner labels in meeting action lists.',
            'Understood.'))]
        source[0]['history_profile'] = 'selected'
        holdout = [{'id': 'case-1', 'prompt': 'Review a separate independent report.'}]
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory = sqlite3.Row
            db.executescript(JOURNAL_SCHEMA)
            db.executescript(OBSERVATION_SCHEMA)
            db.execute("INSERT INTO messages(harness,session,turn,role,bindings) "
                       "VALUES('codex','session-1','rule','assistant',?)",
                       (json.dumps({'meeting-actions': 'current-version'}),))
            db.execute("INSERT INTO history_message_profiles VALUES(last_insert_rowid(), 'selected')")

            initial, _ = history_observations(source, holdout=holdout)
            self.assertIsNone(initial[0]['details']['history_bindings'])
            inserted, queued = _store_observations(db, initial)
            self.assertEqual((inserted, len(queued)), (1, 1))
            original = db.execute('SELECT * FROM observations').fetchone()
            self.assertIsNone(json.loads(original['details'])['history_bindings'])

            # A fresh native read under an unrelated exclusion confirms the
            # actual assistant binding for this source turn.
            replay, _ = history_observations(source, holdout=holdout,
                                             excluded={'opted-out-skill'}, db=db)
            self.assertEqual(replay[0]['details']['history_bindings'], ['meeting-actions'])
            self.assertEqual(_store_observations(db, replay), (0, queued))
            refreshed = db.execute('SELECT * FROM observations').fetchone()
            details = json.loads(refreshed['details'])
            self.assertEqual(details['history_bindings'], ['meeting-actions'])
            self.assertEqual((refreshed['id'], refreshed['witness'], refreshed['excerpt']),
                             (original['id'], original['witness'], original['excerpt']))
            self.assertEqual(_without_excluded(db, [refreshed], {'opted-out-skill'}), [refreshed])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0], 1)

            db.execute("UPDATE after_turn_queue SET status='done'")
            unchecked, _ = history_observations(source, holdout=holdout)
            self.assertIsNone(unchecked[0]['details']['history_bindings'])
            self.assertEqual(_store_observations(db, unchecked), (0, []))
            final = db.execute('SELECT * FROM observations').fetchone()
            self.assertEqual(json.loads(final['details'])['history_bindings'], ['meeting-actions'])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM after_turn_queue').fetchone()[0], 1)

    def test_context_is_invisible_to_older_feedback_processing(self):
        rows, _ = history_observations([session(('task', 'Make an action list for this meeting.', 'Done.'))],
                                       turn_ids=['task'])
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(JOURNAL_SCHEMA)
        db.executescript(OBSERVATION_SCHEMA)
        inserted, queued = _store_observations(db, rows)
        self.assertEqual((inserted, len(queued)), (1, 1))
        row = db.execute('SELECT * FROM observations').fetchone()
        self.assertEqual(row['kind'], 'historical_context')
        details = json.loads(row['details'])
        self.assertNotIn('review_turn', details)
        self.assertEqual(details['history_feedback_turn'], 'task')
        self.assertEqual(_evidence(row)['kind'], 'historical_context')

    def _archive_consent_fixture(self, root, *, archived_prior=False):
        state = root / 'state'
        state.mkdir()
        journal = state / 'journal.sqlite'
        with closing(sqlite3.connect(journal)) as db:
            db.row_factory = sqlite3.Row
            db.executescript(REFLECTION_SCHEMA)
            db.executescript(OBSERVATION_SCHEMA)
            observations = [
                (1, 'current-witness', 'session-current', 'turn-current', '{}'),
            ]
            if archived_prior:
                observations.append((2, 'prior-witness', 'session-prior', 'turn-prior',
                                    json.dumps({'history_import': True})))
            for observation_id, witness, session_id, turn_id, details in observations:
                db.execute(
                    'INSERT INTO observations '
                    '(id,witness,harness,session,turn,kind,topic,skill,version,independent,excerpt,case_id,details) '
                    'VALUES (?,?,\'codex\',?,?,\'correction\',\'same-topic\',NULL,NULL,\'owner\',?,NULL,?)',
                    (observation_id, witness, session_id, turn_id, 'Keep owner labels in action lists.', details),
                )
            if archived_prior:
                db.execute('INSERT INTO learning_lessons VALUES (?,?,?,?,?,?,?)', (
                    'prior-lesson', 1, 'same-topic', '[]', '[2]',
                    json.dumps({'rule': 'Preserve labels', 'applies_when': 'Making action lists'}),
                    'prior-candidate',
                ))
            db.execute('INSERT INTO learning_lessons VALUES (?,?,?,?,?,?,?)', (
                'current-lesson', 1, 'same-topic', '[]', '[1]',
                json.dumps({'rule': 'Keep the current labels', 'applies_when': 'Making action lists'}),
                'current-candidate',
            ))
            db.commit()
        return state

    def test_unscoped_paired_owner_rule_cannot_be_rebound_at_the_final_write(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = self._archive_consent_fixture(root)
            record = {'id': 'current-candidate', 'kind': 'revision',
                      'lesson': {'lesson_id': 'current-lesson'}}
            with closing(sqlite3.connect(state / 'journal.sqlite')) as db, db:
                details = {'history_import': True, 'historical_context': False, 'review_turn': 'turn-current',
                           'history_bindings': ['meeting-actions']}
                rule = 'Remember: For future sessions, always preserve owner labels in meeting action lists.'
                db.execute('UPDATE observations SET details=?, excerpt=?', (json.dumps(details), rule))
                db.execute('UPDATE learning_lessons SET lesson=?', (json.dumps({'repeated_lesson_id': 'seed'}),))
            config = {'state': state, 'automation': {'auto_apply': True, 'improve': True}}
            with (patch('scripts.learning_history._approved_scope', return_value=config),
                  patch('scripts.learning_history._verify_owner_sources',
                        side_effect=AssertionError('cannot substitute the active profile')),
                  self.assertRaisesRegex(ReviewConflict, 'profile')):
                require_current_archive_consent(root, state, record)

    def test_legacy_candidate_with_archived_prior_rule_requires_reflection_again(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            state = self._archive_consent_fixture(Path(temporary), archived_prior=True)
            record = {'id': 'current-candidate', 'kind': 'new',
                      'lesson': {'lesson_id': 'current-lesson'}}
            with self.assertRaisesRegex(ReviewConflict, 're-reflect'):
                require_current_archive_consent(Path(temporary), state, record)

    def test_legacy_live_candidate_without_history_does_not_reread_archive(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            state = self._archive_consent_fixture(Path(temporary))
            record = {'id': 'current-candidate', 'kind': 'new',
                      'lesson': {'lesson_id': 'current-lesson'}}
            with patch('scripts.learning_history._read_history') as read_history:
                require_current_archive_consent(Path(temporary), state, record)
            read_history.assert_not_called()


if __name__ == '__main__':
    unittest.main()
