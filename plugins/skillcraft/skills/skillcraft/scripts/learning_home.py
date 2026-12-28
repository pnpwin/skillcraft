"""Route attributable, portable project corrections to an enrolled home skill."""
from contextlib import ExitStack, closing, contextmanager, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3

from scripts.learning_automation import permits
from scripts.learning_scheduler_registry import EnrollmentUnavailable, Inspection, InspectionStopped, WorkerInspection


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS home_skill_reads (
        harness TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
        target TEXT NOT NULL, PRIMARY KEY (harness, session, turn)
    )""",
    """CREATE TABLE IF NOT EXISTS home_lesson_routes (
        witness TEXT PRIMARY KEY, harness TEXT NOT NULL, session TEXT NOT NULL,
        turn TEXT NOT NULL, source_turn TEXT NOT NULL, target TEXT NOT NULL,
        rule TEXT, status TEXT NOT NULL, reason TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS received_home_lessons (
        lesson TEXT PRIMARY KEY, witness TEXT NOT NULL UNIQUE
    )""",
)

_TEACHING = re.compile(r'^(?:correction|remember|how to do it|исправление|поправка|запомни|делай так)\s*:\s*', re.I)
_ACK = re.compile(r'(?<=[.!?])\s+(?:(?:reply|respond)(?:\s+with)?|ответь)\s+ack(?:\s+only)?[.!]?$', re.I)
_SCOPED = re.compile(
    r'\b(?:this\s+(?:project|repository|workspace|ticket|run|chat|session)|'
    r'customer|client|confidential|private|internal|production|credential|password|token)\b'
    r'|(?:эт[а-я]+\s+(?:проект[а-я]*|репозитор[а-я]+|сесси[а-я]+|тикет[а-я]*)'
    r'|конфиденциал[а-я]*|секрет[а-я]*|заказчик[а-я]*|парол[а-я]*|токен[а-я]*)', re.I)
_RESOURCE = re.compile(r'(?<![\w/.-])(?:references|scripts)/[a-zA-Z][a-zA-Z_.-]*(?:/[a-zA-Z][a-zA-Z_.-]*)*')
_VALUE = re.compile(r'\d|[~/:@=<>\[\]{}"«»“”‘’`\\]|[\x00-\x1f]')
# Capitalized identifiers in a sentence can name a person, organization,
# project, or host. Keep a small vocabulary of public technical terms.
_PUBLIC_TERMS = frozenset({
    'API', 'Bash', 'CLI', 'CSV', 'HTML', 'JSON', 'Markdown', 'PowerShell', 'Python',
    'SHA', 'SQL', 'SQLite', 'TSV', 'URI', 'URL', 'UTC', 'Windows', 'XLSX', 'XML', 'YAML',
})
_DIRECTIVE_STARTS = frozenset({
    'Add', 'Always', 'Compare', 'Create', 'Exclude', 'Include', 'Keep', 'Never',
    'Read', 'Record', 'Report', 'Require', 'Return', 'Update', 'Use', 'When',
    'Всегда', 'Добавь', 'Если', 'Используй', 'Когда', 'Никогда', 'Оставляй',
    'Проверяй', 'Сохраняй', 'Указывай',
})
_WORD = re.compile(r'[^\W\d_]+', re.UNICODE)
_RECIPIENT = re.compile(
    r'\b(?:send|email|mail|notify|forward|upload|share)\b|(?:отправ\w*|перешл\w*|уведом\w*|выгруз\w*)', re.I)
_QUOTED = re.compile(r"'[^']+'")
TASK_KIND = 'home_inference'
TASK_PREFIX = 'home-inference:'
_DISPATCH_LIMIT = 20
AUTOMATIC_RECEIPTS = ('awaiting_timer', 'received_automatic')
TASK_OUTBOX = """CREATE TABLE IF NOT EXISTS home_task_lessons (
    witness TEXT PRIMARY KEY, route TEXT NOT NULL
)"""
TASK_INTAKE = """CREATE TABLE IF NOT EXISTS received_home_task_status (
    witness TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT
)"""
_TASK_TEXT_STARTS = _DIRECTIVE_STARTS | frozenset({
    'Capture', 'Check', 'Collect', 'Describe', 'Diagnose', 'During', 'For', 'If', 'Preserve',
    'Retain', 'Run', 'Save', 'Shell', 'Treat', 'При', 'Собирай', 'Фиксируй',
})
_TASK_PUBLIC_TERMS = _PUBLIC_TERMS | frozenset({'DNS', 'HTTP', 'HTTPS', 'IP', 'SSH', 'SSL', 'TCP', 'TLS'})
PORTABILITY_ERROR = 'The Home lesson needs a portable rule and condition without private values'
VOCABULARY_ERROR = ('The Home lesson needs a portable rule and condition within the owner skill vocabulary. '
                    'Use shared terms without changing the meaning or keep the rule in the project.')


def _schema(db):
    for statement in SCHEMA:
        db.execute(statement)


def _identity(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _enabled(config):
    if not config or config.get('automation_needs_approval') or 'sessions' not in config.get('sources', []):
        return False
    policy = config.get('automation') or {}
    return config.get('activity_v1') is True and policy.get('reflect') is True and policy.get('improve') is True


def _require_background(config, role):
    """Capturing an attributed lesson does not authorize another scope to work on it."""
    if not permits(config, 'capture') or not permits(config, 'background'):
        raise ValueError(f'Background Learning is disabled for the {role}')


def _recorded_identity(config):
    return _identity([config['fingerprint'], config.get('approval'), config.get('automation_inputs')])


def _policy_identity(config, *, check=None):
    from scripts.learning_automation import automation_approval

    approved = config.get('automation_inputs')
    if automation_approval(config, recheck=check) != approved:
        raise ValueError('Learning inputs changed since approval')
    return _recorded_identity(config)


def home_configuration(config, *, clock_only=False, strict=False):
    from scripts.learning import config_for

    if config.get('scope') != 'project' or not _enabled(config):
        return None
    try:
        home = config_for(Path.home(), trusted_internal=True, _clock_only=clock_only, _for_recovery=strict)
    except (OSError, KeyError, TypeError, ValueError):
        if strict:
            raise
        return None
    return home if _enabled(home) and home.get('scope') == 'home' else None


def _source(home, name):
    from scripts.learning import skill_source

    settings = home['skills'].get(name)
    if not settings or 'linked_target' in settings:
        raise ValueError('The home skill is no longer an enrolled local source')
    source = skill_source(home, settings)
    if not source.is_relative_to(home['root']):
        raise ValueError('The home skill is outside the authorized home scope')
    return source


def _task_text(text, project, limit):
    from scripts.learning import sanitize

    if (not isinstance(text, str) or not 12 <= len(text) <= limit or text != text.strip()
            or sanitize(text) != text or len(text.splitlines()) != 1 or _VALUE.search(text)
            or _SCOPED.search(text) or _RECIPIENT.search(text) or _QUOTED.search(text)
            or re.search(r'[?;]|\b[a-zA-Z]+\.[a-zA-Z]+\b|(?:^|\s)--?\w', text)
            or len(text.split()) < 4):
        return False
    name = project.name
    if len(name) > 2 and re.search(r'(?<![\w-])' + re.escape(name) + r'(?![\w-])', text, re.I):
        return False
    return all(word in _TASK_PUBLIC_TERMS or (index == 0 and word in _TASK_TEXT_STARTS)
               or not any(letter.isupper() for letter in word)
               for sentence in re.split(r'(?<=[.!?])\s+', text)
               for index, word in enumerate(_WORD.findall(sentence)))


# Cross-scope inferences cannot introduce a new project-specific vocabulary
# into Home. Extra terms must already occur in the enrolled owner's own file.
_SHARED_WORDS = frozenset("""
a about above across action after all also an and any are as at available be before both but by can each
else empty failed for found from has if in include including into is it its limit missing never no not of
on once only or other out over per same separate so still than that the their them then this to under up
use using visible was when whether which while with without within were will would check show record
preserve collect keep verify read capture compare label describe state document note count summarize
report reporting require avoid treat distinguish extract use explain identify select specify return indicate
changes data different actual requested evidence value values results result input inputs output outputs
format file files fields field row rows table total totals column columns source sources number numbers
filter filters group groups list order name names review change text page section link links range time
interval period scope site sites coverage dashboard dashboards series mean average difference differences
interface interfaces direction traffic rate rates sample sampling raw estimated omitted skipped logs log
error errors exit code codes status success successful failure failures standard stream streams stdout
stderr command commands running shell test tests checking diagnostic diagnostics message messages network
connection connections connect connected attempt attempts timeout timed window cause conditions before
remains remain uncertain incomplete available cannot establish established does did do during original
neither nor retry counts end start separately run operations operation finding findings outcome outcomes
user request requests supply supplies supplied destination destinations port ports probe probes silent
quiet stay stays exits successfully unsuccessfully reports returns errors succeeds fails process processes
""".split())


def _owner_vocabulary(source, rule, condition):
    from scripts.learning import read_regular
    from scripts.learning_instruction_context import TASK_SKILL_BYTES

    current = read_regular(source / 'SKILL.md', max_bytes=TASK_SKILL_BYTES)
    if not current:
        return False
    known = set(_WORD.findall(current[0].decode('utf-8').casefold()))
    public = {word.casefold() for word in _TASK_PUBLIC_TERMS | _TASK_TEXT_STARTS}
    for text in (rule, condition):
        if not re.fullmatch(r'[^\W\d_]+(?:[ ,.-]+[^\W\d_]+)*\.?', text):
            return False
        if not set(_WORD.findall(text.casefold())) <= known | public | _SHARED_WORDS:
            return False
    return True


def _task_source(home, name):
    from scripts.learning import read_regular
    from scripts.learning_experience import holdout_resource_guard
    from scripts.learning_instruction_context import TASK_SKILL_BYTES
    from scripts.learning_worker import EDITABLE, editable_path

    source = _source(home, name)
    if name in home.get('excluded_skills', ()):
        raise ValueError('The selected skill is excluded from Home Learning')
    settings = home['skills'][name]
    markdown = editable_path(source, 'SKILL.md', settings.get('editable', EDITABLE))
    protected = holdout_resource_guard(home)
    saved = None if protected(markdown, None) else read_regular(markdown, max_bytes=TASK_SKILL_BYTES)
    if not saved or protected(markdown, saved[0]):
        raise ValueError('The selected Home skill contains protected holdout material')
    return source


def task_target(project, name, receipt):
    """Resolve an exact catalog version against the independently enrolled Home source."""
    from scripts.utils import tree_hash

    home = home_configuration(project)
    if home is None or project.get('task_profile'):
        raise ValueError('Enable Home Learning independently before routing a personal-skill lesson')
    _require_background(project, 'originating project')
    _require_background(home, 'destination')
    if name in project.get('excluded_skills', ()):
        raise ValueError('The selected skill is excluded from project Learning')
    source, version = receipt
    owned = _task_source(home, name)
    if owned != source or tree_hash(owned) != version:
        raise ValueError('The exact reviewed source is not the current enrolled Home skill')
    return {'name': name, 'version': version, 'path': str(owned), 'project_root': str(project['root']),
            'project_policy': _policy_identity(project), 'home_policy': _policy_identity(home)}


def stage_task_lesson(db, project, target, lesson, rows, proposal):
    """Commit a minimized outbox entry with the project lesson in one transaction."""
    from scripts import learning_tasks
    from scripts.learning_reflection import _holdout_cases, _holdout_text_matches

    current = task_target(project, target['name'], (Path(target['path']), target['version']))
    if current != target:
        raise ValueError('The Home enrollment changed during project Reflect')
    rule, condition = proposal['rule'], proposal['applies_when']
    protected, _ = _holdout_text_matches(_holdout_cases(project, db), task_text=True)
    if (not _task_text(rule, project['root'], 700) or not _task_text(condition, project['root'], 350)
            or protected(rule) or protected(condition)):
        raise ValueError(PORTABILITY_ERROR)
    if not _owner_vocabulary(Path(target['path']), rule, condition):
        raise ValueError(VOCABULARY_ERROR)
    cited = [row for row in rows if row['id'] in lesson['source_ids']]
    bindings = {(row['skill'], row['version']) for row in cited if row['skill']}
    if not cited or (bindings and bindings != {(target['name'], target['version'])}):
        raise ValueError('The cited project evidence does not govern this Home skill version')
    learning_tasks.validate(db, project, cited)
    verified = [row for row in cited if str(row['id']) in lesson.get('task_results', {})]
    independent = len({row['independent'] for row in verified})
    # Hash native results locally, without disclosing their content or session identifiers.
    provenance = _identity(sorted(lesson.get('task_results', {}).values()))
    route = {'origin_lesson': lesson['lesson_id'], 'target': target, 'rule': rule, 'condition': condition,
             'provenance': provenance, 'verified_pair': independent >= 2 and len(verified) == len(cited)}
    from scripts.learning_route_proof import assess
    from scripts.learning_deliverables import digest

    if not lesson.get('task_evidence') or not (lesson.get('dialogue_digest') or route['verified_pair']):
        raise ValueError('Keep this suggestion in the project until task results can be independently checked')
    try:
        proof = assess(project, db, cited, lesson, target)
    except PermissionError:
        raise
    except (OSError, KeyError, TypeError, ValueError, RuntimeError) as error:
        raise ValueError(f'Project review did not authorize transfer to Home: {error}') from error
    lesson['transfer_review'] = proof
    route['review_hash'] = digest(proof)
    witness = route['id'] = _identity(route)
    db.execute(TASK_OUTBOX)
    db.execute('INSERT OR IGNORE INTO home_task_lessons VALUES(?,?)', (witness, json.dumps(route, ensure_ascii=False)))
    stored = db.execute('SELECT route FROM home_task_lessons WHERE witness=?', (witness,)).fetchone()
    if json.loads(stored['route']) != route:
        raise ValueError('The saved project route differs from the current proposal')
    return witness


def verify_task_review(route, *, original=None, check=None):
    from scripts.learning import config_for
    from scripts.learning_route_proof import verify

    root = Path(route['target']['project_root'])
    project = config_for(root, trusted_internal=True)
    if check and not project:
        raise InspectionStopped
    if not project or project['root'] != root or _policy_identity(project, check=check) != route['target']['project_policy']:
        raise ValueError('Origin policy changed since the project assessment')
    with _origin_outbox(project, check=check) as origin:
        origin.execute('BEGIN')
        _check_task_origin(origin, route)
        if check:
            check()
        verify(origin, project, route, original=original)


@contextmanager
def _origin_outbox(project, *, check=None):
    if check:
        check()
    journal = project['state'] / 'journal.sqlite'
    if journal.resolve(strict=True) != journal or not journal.is_file():
        raise ValueError('The origin journal no longer matches its enrolled scope')
    with closing(sqlite3.connect(journal.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        yield Inspection(db, check) if check else db


def _check_task_route(home, project, route, *, check_version=True, check=None):
    from scripts.utils import tree_hash

    target = route['target']
    current = home_configuration(project) if project else None
    if check and current is None:
        raise InspectionStopped
    if (current is None or home.get('scope') != 'home' or current['root'] != home['root']
            or _policy_identity(current, check=check) != target['home_policy']
            or _policy_identity(home, check=check) != target['home_policy']):
        raise ValueError('Home Learning approval changed before the inferred lesson could be used')
    _require_background(current, 'destination')
    _require_background(project, 'originating project')
    if (str(project['root']) != target['project_root'] or _policy_identity(project, check=check) != target['project_policy']
            or target['name'] in project.get('excluded_skills', ())):
        raise ValueError('Project Learning approval changed before the inferred lesson could be used')
    if check:
        check()
    source = _task_source(current, target['name'])
    if str(source) != target['path'] or (check_version and tree_hash(source) != target['version']):
        raise ValueError('The reviewed Home skill moved or changed. Reflect against its current version.')
    if set(route) - {'target', 'condition', 'rule', 'provenance', 'verified_pair', 'origin_lesson', 'id', 'review_hash'}:
        raise ValueError('Unexpected fields in inferred route')
    if set(target) != {'name', 'version', 'path', 'project_root', 'project_policy', 'home_policy'}:
        raise ValueError('Unexpected fields in inferred target')
    if (not _task_text(route['rule'], project['root'], 700)
            or not _task_text(route['condition'], project['root'], 350)
            or not _owner_vocabulary(source, route['rule'], route['condition'])
            or type(route['verified_pair']) is not bool
            or not all(isinstance(route[key], str) and re.fullmatch(r'[0-9a-f]{64}', route[key])
                       for key in ('id', 'origin_lesson', 'provenance', 'review_hash'))):
        raise ValueError('The inferred lesson is not portable or lacks bounded provenance')


def _check_task_origin(origin, route):
    """Verify provenance without loading the originating task's prompts, answers, or fixtures."""
    from scripts.learning_deliverables import digest

    saved = origin.execute('''SELECT json_extract(lesson,'$.status') AS status,
            json_extract(lesson,'$.transfer_review') AS review,
            json_extract(lesson,'$.home_witness') AS witness, json_extract(lesson,'$.source_ids') AS source_ids,
            json_extract(lesson,'$.task_results') AS task_results, json_extract(lesson,'$.name') AS name,
            json_extract(lesson,'$.rule') AS rule, json_extract(lesson,'$.applies_when') AS condition
        FROM learning_lessons WHERE id=?''', (route['origin_lesson'],)).fetchone()
    target = route['target']
    if (not saved or saved['status'] != 'routed_to_home' or saved['witness'] != route['id']
            or not saved['review'] or digest(json.loads(saved['review'])) != route['review_hash']
            or (saved['name'], saved['rule'], saved['condition']) != (target['name'], route['rule'], route['condition'])):
        raise ValueError('The originating Reflect lesson did not authorize this exact Home route')
    observations = origin.execute('''SELECT id, skill, version,
            json_extract(details,'$.native_result.proof_hash') AS proof,
            dense_rank() OVER (ORDER BY independent) AS independence
        FROM observations WHERE kind='task' AND id IN (SELECT value FROM json_each(?))''',
        (saved['source_ids'],)).fetchall()
    results = {str(row['id']): row['proof'] for row in observations if row['proof']}
    independent = len({row['independence'] for row in observations if row['proof']})
    witness = _identity({key: value for key, value in route.items() if key != 'id'})
    if (witness != route['id'] or not observations or len(observations) != len(json.loads(saved['source_ids']))
            or any(row['skill'] and (row['skill'], row['version']) != (target['name'], target['version'])
                   for row in observations)
            or results != json.loads(saved['task_results']) or _identity(sorted(results.values())) != route['provenance']
            or (independent >= 2 and len(results) == len(observations)) != route['verified_pair']):
        raise ValueError('The originating Reflect result no longer supports this inferred rule')


def _task_grants(home, project):
    """Keep an interrupted handoff distinct from a decision about the rule."""
    def check(*, destination=None):
        try:
            current = _recheck_grant(home, 'destination', current=destination)
            _recheck_grant(project, 'originating project')
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise InspectionStopped from error
        if current.get('continuous_v1') != home.get('continuous_v1'):
            raise InspectionStopped
        return True

    return check


def _verify_intake(home, project, route, origin, check):
    _check_task_route(home, project, route, check=check)
    check()
    verify_task_review(route, check=check)
    check()
    _check_task_route(home, project, route, check=check)
    saved = origin.execute('SELECT route FROM home_task_lessons WHERE witness=?', (route['id'],)).fetchone()
    if not saved or json.loads(saved['route']) != route:
        raise ValueError('The project outbox changed during Home intake')
    _check_task_origin(origin, route)
    check()


def receive_task_lessons(home, project_root, *, witness=None, automatic=False):
    """Owner-only intake, with read-only access to the explicit origin outbox."""
    try:
        with _task_intake(home, project_root) as transfer:
            return _receive_task_lessons(transfer, witness=witness, automatic=automatic)
    except InspectionStopped as error:
        if automatic:
            return []
        raise ValueError('Project and Home Learning must both be approved for intake') from error


def _task_project(project_root):
    from scripts.learning import config_for

    try:
        project = config_for(project_root, trusted_internal=True, _clock_only=True)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise InspectionStopped from error
    if not project or project.get('scope') != 'project' or project['root'] != project_root:
        raise InspectionStopped
    return project


def task_launch_approved(home, project_root):
    try:
        return _task_grants(home, _task_project(project_root))()
    except InspectionStopped:
        return False


class _TaskIntake:
    """One read-only origin and approval snapshot, valid through handoff."""

    def __init__(self, home, project, origin, check):
        self.home = home
        self.project = project
        self.origin = origin
        self.check = check
        self.version = origin.execute('PRAGMA data_version').fetchone()[0]
        self.accepted = {}
        self.validation_files = any(
            x.get('datasets', {}).get('holdout') for x in (project.get('approval') or {}).values())

    def proof_current(self):
        # The runner can wait behind a foreground turn after intake. Watch
        # the original journal and separate validation files until dispatch.
        # Route guards check the individual skill version.
        from scripts.learning_reflection import _holdout_cases

        try:
            if self.accepted and self.validation_files:
                _holdout_cases(self.project, self.origin)
            # Inspection checks both grants before each statement. A rejection
            # from an unstable snapshot also needs a fresh decision.
            if self.origin.execute('PRAGMA data_version').fetchone()[0] != self.version:
                raise InspectionStopped
        except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as error:
            raise InspectionStopped from error

    def confirm(self):
        # A later lesson can outlive an earlier approval or target.
        for route in self.accepted.values():
            self.check()
            try:
                _check_task_route(self.home, self.project, route, check=self.check)
            except (OSError, KeyError, TypeError, ValueError) as error:
                raise InspectionStopped from error
        self.proof_current()
        self.check()


@contextmanager
def _task_intake(home, project_root):
    project = _task_project(project_root)
    if home.get('scope') != 'home' or not _enabled(home):
        raise ValueError('Receive project task lessons from the enrolled Home worker')
    check = _task_grants(home, project)
    with _origin_outbox(project, check=check) as origin:
        yield _TaskIntake(home, project, origin, check)


def _receive_task_lessons(transfer, *, witness, automatic):
    from scripts.learning import connection
    from scripts.learning_after_turn import enqueue_observations
    from scripts.learning_journal_schema import migration
    from scripts.learning_observations import write_observation

    home, project, origin, check = transfer.home, transfer.project, transfer.origin, transfer.check
    if not origin.execute("SELECT 1 FROM sqlite_master WHERE name='home_task_lessons'").fetchone():
        return []
    entries = origin.execute('SELECT witness,route FROM home_task_lessons WHERE ? IS NULL OR witness=? ORDER BY rowid',
                             (witness, witness)).fetchall()
    if not entries:
        return []
    outcomes = []
    with connection(home, route_grants=check) as db:
        with migration(db, check):
            _schema(db)
            db.execute(TASK_INTAKE)
        for entry in entries:
            check()
            witness = entry['witness']
            prior = db.execute('SELECT status FROM received_home_task_status WHERE witness=?', (witness,)).fetchone()
            if automatic and prior and prior[0] != 'awaiting_timer':
                # The ordinary wake names an origin, not individual lessons.
                # Do not convert an existing manual receipt into a timer job.
                continue
            outcome = {'witness': witness}
            outcomes.append(outcome)
            try:
                route = json.loads(entry['route'])
                if route['id'] != witness:
                    raise ValueError('The inferred lesson no longer matches the origin outbox')
                target = route['target']
                lesson = _identity([TASK_KIND, target['path'],
                                    ' '.join(route['condition'].casefold().split()),
                                    ' '.join(route['rule'].casefold().split())])
                original = db.execute('SELECT witness FROM received_home_lessons WHERE lesson=?', (lesson,)).fetchone()
                if original and original['witness'] != witness:
                    outcome['status'] = 'duplicate'
                    continue
                topic = TASK_PREFIX + witness
                if original:
                    queued = db.execute('SELECT id,status FROM after_turn_queue WHERE topic=?', (topic,)).fetchone()
                    if queued and queued['status'] == 'done':
                        outcome['status'] = 'already_received'
                        continue
                _verify_intake(home, project, route, origin, check)
                if not original:
                    harnesses = home['automation'].get('harnesses') or {}
                    if not harnesses:
                        raise ValueError('Configure an approved Home model before reviewing the inferred rule')
                    db.execute('INSERT INTO received_home_lessons VALUES(?,?)', (lesson, witness))
                    check()
                    write_observation(db, next(iter(harnesses)), witness, witness, witness,
                                      TASK_KIND, topic, topic, bindings={target['name']: target['version']},
                                      excerpt=route['rule'], details={'home_inference': route})
                    check()
                row = db.execute('SELECT * FROM observations WHERE topic=? AND kind=?', (topic, TASK_KIND)).fetchone()
                check()
                enqueue_observations(db, [row], allowed_hermes_turns={witness})
                check()
                queued = db.execute('SELECT id FROM after_turn_queue WHERE topic=?', (topic,)).fetchone()
                outcome.update(status='received', queue_id=queued['id'])
                transfer.accepted[target['path'], target['version']] = route
            except (OSError, KeyError, TypeError, ValueError) as error:
                outcome.update(status='needs_review', reason=str(error))
            finally:
                if 'status' in outcome:
                    # Preserve a specific wake across a crash or backoff. An
                    # explicit read must not cancel an existing timer handoff.
                    status = outcome['status']
                    if 'queue_id' in outcome:
                        if automatic:
                            # Until the timer or the timerless worker takes over,
                            # keep the originating project's wake retryable.
                            status = 'awaiting_timer'
                        elif prior and prior[0] in AUTOMATIC_RECEIPTS:
                            status = prior[0]
                    check()
                    db.execute('INSERT OR REPLACE INTO received_home_task_status VALUES(?,?,?)',
                               (witness, status, outcome.get('reason')))
        # A writer may have waited while the owner withdrew either grant.
        # Raising inside the transaction rolls back observations and receipts together.
        transfer.confirm()
    return outcomes


def _acknowledge_intake(db, intake, status, check):
    check()
    db.executemany("UPDATE received_home_task_status SET status=? WHERE witness=? AND status='awaiting_timer'",
                   ((status, entry['witness']) for entry in intake if 'queue_id' in entry))
    check()
    db.commit()


def process_task_lessons(home, project_root, *, lock_fd=None, witness=None, scheduled=False):
    from scripts.learning import connection, wake
    from scripts.learning_dispatch import automatic
    from scripts.learning_scheduler import policy, preflight_deferred, service_queue_allowed, start
    from scripts.learning_worker import project_lock, work_imported_history

    if scheduled and (lock_fd is None or policy(home) is None):
        raise ValueError('A scheduled Home handoff requires an approved timer and its worker lock')
    with project_lock(home, lock_fd):
        from scripts.learning_experience_publish import recover_interrupted

        if recovered := recover_interrupted(home):
            return {'status': 'interrupted', 'rolled_back': recovered}
        background = lock_fd is not None
        routed = background and policy(home) is not None
        intake = []
        review = []
        try:
            with _task_intake(home, project_root) as transfer:
                check = transfer.check
                intake = _receive_task_lessons(transfer, witness=witness, automatic=background)
                queue_ids = [item['queue_id'] for item in intake if 'queue_id' in item]
                if not queue_ids:
                    return {'intake': intake, 'review': []}
                # A normal Home wake cannot reconstruct the project's outbox selector.
                # Make intake durable before yielding to a foreground turn or backoff.
                with connection(home, route_grants=check) as db, automatic(home, db, background=background):
                    transfer.confirm()
                    if routed:
                        # Arm the timer before acknowledging the project wake.
                        try:
                            armed = start(home)
                        except (OSError, ValueError):
                            armed = False
                        if not armed:
                            return {'intake': intake, 'review': [], 'status': 'not_due',
                                    'reason': 'scheduler_unavailable', 'preflight_deferred': True}
                        _acknowledge_intake(db, intake, 'received_automatic', transfer.confirm)
                        if scheduled:
                            # A timer-driven retry owns intake only. The Home timer
                            # now owns review, including its quiet time and budget.
                            return {'intake': intake, 'review': []}
                        if not service_queue_allowed(home) or preflight_deferred(db, home, routed=True):
                            return {'intake': intake, 'review': [], 'status': 'not_due', 'preflight_deferred': True}
                    check()
                    if background:
                        review = work_imported_history(home, db, queue_ids, transfer_check=transfer.proof_current)
                    else:
                        review = work_imported_history(home, db, queue_ids)
                    if background and not routed:
                        # A deferred batch can leave its row and all later rows
                        # pending. Only the durable queue knows what finished.
                        check()
                        done = {row[0] for row in db.execute(
                            "SELECT id FROM after_turn_queue WHERE status='done' AND id IN (SELECT value FROM json_each(?))",
                            (json.dumps(queue_ids),))}
                        _acknowledge_intake(db, [r for r in intake if r.get('queue_id') in done], 'received', check)
        except InspectionStopped as error:
            if not background:
                raise ValueError('Project and Home Learning must both be approved for intake') from error
            return {'intake': intake, 'review': review, 'status': 'approval_changed'}
    if (routed or not background) and any(item['status'] == 'scheduled_due' for item in review):
        # Acknowledging intake prevents a second project wake. Release the
        # inherited lock first so the normal Home worker can run its due batch
        # and drain the existing queue under the ordinary budget.
        try:
            check()
            wake(home)
        except InspectionStopped:
            return {'intake': intake, 'review': review, 'status': 'approval_changed'}
    return {'intake': intake, 'review': review}


def _task_destination(project, *, witness=None, scheduled_db=None, dry_run=False):
    """Compare project witnesses with Home receipts without claiming the transfer."""
    from scripts.learning_scheduler import JournalSnapshotUnavailable, _held, _journal, _snapshot

    home = home_configuration(project, clock_only=scheduled_db is not None)
    if home is None or not permits(project, 'background') or not permits(home, 'background'):
        return
    check = _task_grants(home, project)
    try:
        source = (_origin_outbox(project, check=check) if scheduled_db is None
                  else nullcontext(Inspection(scheduled_db, check)))
        with source as origin:
            if not origin.execute("SELECT 1 FROM sqlite_master WHERE name='home_task_lessons'").fetchone():
                return
            pending = {row[0] for row in origin.execute(
                'SELECT witness FROM home_task_lessons WHERE ? IS NULL OR witness=?', (witness, witness))}
        if not pending or (scheduled_db is not None and _held(home['state'] / 'worker.lock')):
            return
        if (home['state'] / 'journal.sqlite').is_file():
            check()
            receipts = (_snapshot(_journal(home['state']), read_only=True) if dry_run
                        else _origin_outbox(home))
            with receipts as db:
                owner = Inspection(db, check)
                if owner.execute("SELECT 1 FROM sqlite_master WHERE name='received_home_task_status'").fetchone():
                    pending.difference_update(row[0] for row in owner.execute(
                        "SELECT witness FROM received_home_task_status WHERE status!='awaiting_timer' "
                        "AND witness IN (SELECT value FROM json_each(?))", (json.dumps(list(pending)),)))
        check()
    except JournalSnapshotUnavailable:
        # A preview must not report a live Home journal as an empty queue.
        raise
    except (InspectionStopped, OSError, ValueError, sqlite3.Error):
        return
    return home if pending else None


def wake_task_destination(project, *, witness=None, scheduled=False):
    from scripts.learning import wake
    from scripts.learning_scheduler import policy

    if home := _task_destination(project, witness=witness):
        options = {'home_lesson_witness': witness} if witness else {}
        if scheduled and policy(home):
            options['scheduler'] = True
        wake(home, home_lesson_origin=project['root'], **options)


class TransferPaused(ValueError):
    """A missing grant before review is not an evidence verdict."""


def _validate_task_observation(home, row, route, *, check_version):
    target = route['target']
    topic = TASK_PREFIX + route['id']
    if (row['kind'] != TASK_KIND or row['topic'] != topic or row['independent'] != topic
            or row['session'] != route['id'] or row['turn'] != route['id']
            or row['excerpt'] != route['rule'] or row['skill'] != target['name'] or row['version'] != target['version']):
        raise ValueError('The inferred Home observation differs from its original route')
    try:
        project = _task_project(Path(target['project_root']))
        check = _task_grants(home, project)
        check()
        _check_task_route(home, project, route, check_version=check_version, check=check)
        with _origin_outbox(project, check=check) as origin:
            saved = origin.execute('SELECT route FROM home_task_lessons WHERE witness=?', (route['id'],)).fetchone()
            _check_task_origin(origin, route)
        check()
    except InspectionStopped as error:
        raise TransferPaused('The project and Home must both allow the inferred lesson') from error
    if saved is None or json.loads(saved['route']) != route:
        raise ValueError('The project outbox no longer supports this exact Home inference')
    return check


def _linked_project_owner(project, bindings):
    from scripts.learning import config_for, skill_source

    if project.get('scope') != 'project' or len(bindings) != 1 or not _enabled(project):
        return None
    name = next(iter(bindings))
    settings = project['skills'].get(name, {})
    if 'linked_target' not in settings:
        return None
    try:
        source = skill_source(project, settings)
        owner = config_for(source, trusted_internal=True)
        if (_enabled(owner) and owner['scope'] == 'project' and owner['root'] != project['root']
                and _source(owner, name) == source):
            return owner
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return None


def remember_read(db, project, home, harness, session, turn, loaded, local_bindings, *, profile=None):
    """Keep immutable native attribution in the original journal only."""
    from scripts.learning import binding, config_for, skill_source

    matches = binding(home, loaded) if home is not None else {}
    owner = home
    if not matches:
        owner = _linked_project_owner(project, local_bindings)
        matches = binding(owner, loaded) if owner is not None else {}
    if not matches:
        return
    _schema(db)
    if len(matches) != 1:
        target = {'reason': 'Several skill sources were loaded in the original turn'}
    else:
        name, version = next(iter(matches.items()))
        try:
            shared = config_for(project['root'], trusted_internal=True) if profile is not None else project
            if not _enabled(shared) or (profile is not None and not project.get('auto_import')):
                return
            if name in shared.get('excluded_skills', ()):
                return
            source = _source(owner, name)
            local = project['skills'].get(name, {})
            alias_of_owner = (local_bindings == {name: version} and 'linked_target' in local
                              and skill_source(project, local) == source)
            if local_bindings and not alias_of_owner:
                target = {'reason': 'Several skill sources were loaded in the original turn'}
            else:
                target = {'name': name, 'version': version, 'path': str(source),
                          'project_root': str(shared['root']), 'project_policy': _policy_identity(shared),
                          'home_policy': _policy_identity(owner)}
                if owner['scope'] == 'project':
                    if not alias_of_owner or _linked_project_owner(shared, {name: version}) != owner:
                        raise ValueError('The linked source is not independently enrolled')
                    target['owner_root'] = str(owner['root'])
                if alias_of_owner:
                    target['project_link'] = local['source']
                if profile is not None:
                    target['profile'] = str(profile)
        except (OSError, KeyError, TypeError, ValueError):
            target = {'reason': 'The source or its Learning approval changed'}
    db.execute('INSERT OR IGNORE INTO home_skill_reads VALUES(?,?,?,?)',
               (harness, session, turn, json.dumps(target)))


def _has_named_entity(text):
    for sentence in re.split(r'(?<=[.!?])\s+', text):
        words = _WORD.findall(sentence)
        for index, word in enumerate(words):
            if word in _PUBLIC_TERMS or (index == 0 and word in _DIRECTIVE_STARTS):
                continue
            if any(letter.isupper() for letter in word):
                return True
    return False


def _portable_rule(text, project):
    from scripts.learning import sanitize
    from scripts.learning_reflection import _FUTURE_RULE, _HEDGE

    rule = _ACK.sub('', _TEACHING.sub('', text.strip())).strip()
    if not 12 <= len(rule) <= 680 or sanitize(rule) != rule or '[redacted]' in rule:
        return None
    resources_removed = _RESOURCE.sub('', rule)
    # Reject data-shaped literals and scope-specific requests without sending
    # either the prior turn or the proposed instruction to a provider.
    if (_VALUE.search(resources_removed) or _SCOPED.search(rule) or _HEDGE.search(rule)
            or _has_named_entity(resources_removed) or _RECIPIENT.search(rule) or _QUOTED.search(rule)
            or not _FUTURE_RULE.search(rule) or '?' in rule):
        return None
    name = project.name
    if len(name) > 2 and re.search(r'(?<![\w-])' + re.escape(name) + r'(?![\w-])', rule, re.I):
        return None
    return rule


def record_feedback(db, config, harness, session, turn, source_turn, text, kind):
    """Stage an attributable correction, or retain an actionable reason locally."""
    _schema(db)
    original = db.execute('SELECT target FROM home_skill_reads WHERE harness=? AND session=? AND turn=?',
                          (harness, session, source_turn)).fetchone()
    if original is None:
        return False
    target = json.loads(original['target'])
    reason = target.get('reason')
    rule = None
    if reason is None and kind == 'correction':
        rule = _portable_rule(text, config['root'])
    if rule is None and reason is None:
        reason = 'The feedback does not contain a portable future instruction'
    if rule and not permits(config, 'background'):
        reason = 'Background Learning is disabled for the originating project'
        rule = None
    db.execute('INSERT OR IGNORE INTO home_lesson_routes VALUES(?,?,?,?,?,?,?,?,?)',
               (_identity([str(config['root']), harness, session, turn, source_turn]), harness,
                session, turn, source_turn, original['target'], rule,
                'pending' if rule else 'needs_review', reason))
    return True


def import_profile_routes(db, profile_db, session, project, profile):
    """Copy the minimized outbox after the native Hermes import was authorized."""
    if not profile_db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='home_lesson_routes'").fetchone():
        return
    _schema(db)
    entries = profile_db.execute(
        """SELECT r.* FROM home_lesson_routes r
           JOIN hermes_activity_turns t ON t.session=r.session AND t.turn=r.turn
           WHERE r.session=? AND r.harness='hermes'""", (session,))
    for row in entries:
        # A profile outbox cannot delegate its checks to another project or
        # omit its own enrollment when copying a pending rule.
        if row['status'] == 'pending':
            try:
                target = json.loads(row['target'])
                if (not isinstance(target, dict) or target.get('profile') != str(profile)
                        or target.get('project_root') != str(project)):
                    continue
            except (TypeError, ValueError):
                continue
        db.execute('INSERT OR IGNORE INTO home_lesson_routes VALUES(?,?,?,?,?,?,?,?,?)', tuple(row))


class _CorrectionPaused(ValueError):
    """A pending rule still needs its original approvals before it can move."""


def _require_profile_location(profile):
    if not profile.is_absolute():
        raise ValueError('The originating Hermes profile is not absolute')
    try:
        current = profile.resolve(strict=True)
    except (OSError, RuntimeError) as error:  # Python 3.11 raises RuntimeError for a link loop.
        raise _CorrectionPaused('The originating Hermes profile is unavailable') from error
    if current != profile:
        raise _CorrectionPaused('The originating Hermes profile moved')


def _recheck_grant(approved, role, *, profile=None, current=None):
    """Re-read consent after the slower source and version checks, without another inventory."""
    from scripts.learning import config_for

    if profile is not None:
        _require_profile_location(profile)
    if current is None:
        current = config_for(approved['root'], trusted_internal=True, hermes_home=profile, _clock_only=True)
    fields = ('root', 'scope', 'state', 'fingerprint', 'approval', 'automation_inputs', 'auto_import')
    if not _enabled(current) or any(current.get(key) != approved.get(key) for key in fields):
        raise ValueError(f'Learning approval changed for the {role}')
    _require_background(current, role)
    return current


def _correction_config(root, *, profile=None, clock_only=False):
    from scripts.learning import config_for

    try:
        return config_for(root, trusted_internal=True, hermes_home=profile, _clock_only=clock_only)
    except (EnrollmentUnavailable, OSError, KeyError, TypeError, ValueError) as error:
        raise _CorrectionPaused('Cannot confirm Learning approval for the correction') from error


def _matches_policy(config, identity, *, clock_only=False):
    try:
        return (_recorded_identity(config) if clock_only else _policy_identity(config)) == identity
    except (OSError, KeyError, TypeError, ValueError):
        # An approved case, fixture or runner may be temporarily unavailable.
        return False


def _input_paths(config):
    """Cover the files in an already verified automation approval, including app resources."""
    inputs = config['automation_inputs']
    for splits in inputs['cases'].values():
        for case in splits.values():
            yield config['root'] / case['path']
            for name in case['fixtures']:
                yield config['root'] / name
    binary = inputs['binary']
    if not binary:
        return
    configured, runner = Path(binary['configured_path']), Path(binary['path'])
    if configured.resolve(strict=True) != runner:
        raise _CorrectionPaused('The approved runner moved')
    yield configured
    yield runner
    bundle = binary.get('package_root') or binary.get('bundle')
    if bundle:
        root = Path(bundle)
        if root.resolve(strict=True) != root:
            raise _CorrectionPaused('The approved runner package moved')
        yield root
        yield from root.rglob('*')


def _grant_versions(scopes, *, inputs):
    """Detect a change to an earlier grant while reading the remaining ones."""
    from scripts.learning import CONFIG
    from scripts.learning_defaults import PREFERENCES, RECORD, native_root

    home = Path.home().resolve()
    paths = {home / PREFERENCES}
    directories = {home / parent for parent in PREFERENCES.parents}
    for config in scopes:
        root = config['root']
        paths.add(root / CONFIG)
        marker = config['state'] / 'enabled'
        if config.get('hermes'):
            location = config['hermes_skill_home']
            _require_profile_location(location)
            directories.add(location)
        if config.get('managed_defaults'):
            if native_root(root) != root:
                raise _CorrectionPaused('The managed Learning root changed')
            # Managed records depend on the directory owners and modes, and
            # an authored policy at an ancestor can supersede the record.
            if config.get('hermes'):
                base = config['hermes_skill_home']
            else:
                marker = config['state'] / RECORD
                base = home
            directories.update(base / p for p in marker.relative_to(base).parents)
            paths.update(parent / CONFIG for parent in root.parents)
        paths.add(marker)
        if inputs and not config.get('hermes'):
            paths.update(_input_paths(config))
    versions = {}
    for path in paths | directories:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        # Creating the journal can change directory timestamps.
        versions[path] = (info.st_dev, info.st_ino, info.st_uid, info.st_mode)
        if path not in directories:
            versions[path] += (info.st_ctime_ns, info.st_mtime_ns, info.st_size)
    return versions


def _missing_profile_marker(project, location):
    """Only absence can pause a route here. Never read a marker or follow a link."""
    from scripts.learning import learning_state
    from scripts.learning_observations import _open_artifact_directories

    # Only probe below the trusted Home. An external profile or a managed
    # enrollment (which normally has no enabled file) needs the full check.
    home = Path.home().resolve()
    if (project.get('managed_defaults') or home == home.parent or not location.is_relative_to(home)
            or '..' in location.parts
            or os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd
            or os.stat not in os.supports_follow_symlinks
            or not hasattr(os, 'O_NOFOLLOW') or not hasattr(os, 'O_DIRECTORY')):
        return False
    state = learning_state(project['root'], location)
    with ExitStack() as descriptors:
        try:
            fd = _open_artifact_directories((home, *state.relative_to(home).parts), descriptors)
            os.stat('enabled', dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        except (OSError, ValueError):
            # Inconclusive. Use the original checks in their full order.
            pass
    return False


def _correction_owner(home, owner_path, target, *, clock_only=False):
    current_home = _correction_config(owner_path, clock_only=clock_only)
    if (not _enabled(current_home) or (home is not None and current_home['root'] != home['root'])
            or current_home['root'] != owner_path or current_home['scope'] != ('project' if 'owner_root' in target else 'home')
            or not _matches_policy(current_home, target['home_policy'], clock_only=clock_only)):
        raise _CorrectionPaused('Destination Learning approval changed before the lesson could be used')
    return current_home


def _check_target(home, route, *, check_version, harness, after_receipts=None, before_wake=False, origin=None):
    from scripts.learning import skill_source
    from scripts.utils import tree_hash

    target = route['target']
    owner_path = Path(target['owner_root']) if 'owner_root' in target else Path.home().resolve()
    if (origin is not None and harness == 'hermes' and isinstance(target.get('profile'), str)
            and _enabled(origin) and not origin.get('managed_defaults')
            and _recorded_identity(origin) == target['project_policy']
            and ('owner_root' not in target or (owner_path != origin['root'] and 'project_link' in target))):
        # Use the dispatching project's existing grant only to rule out work.
        # Do not open its policy or the profile marker before checking owner inputs.
        owner = _correction_owner(home, owner_path, target, clock_only=True)
        if (permits(owner, 'capture') and permits(owner, 'background')
                and _missing_profile_marker(origin, Path(target['profile']))):
            raise _CorrectionPaused('The originating Hermes profile is no longer approved')
    current_home = _correction_owner(home, owner_path, target)
    path = Path(target['project_root'])
    project = _correction_config(path)
    if (not _enabled(project) or project['scope'] != 'project' or project['root'] != path
            or not _matches_policy(project, target['project_policy'])):
        raise _CorrectionPaused('Project Learning approval changed before the home lesson could be used')
    _require_background(project, 'originating project')
    _require_background(current_home, 'destination')
    if 'owner_root' in target and (owner_path == path or 'project_link' not in target):
        raise ValueError('A cross-project lesson requires an approved link to its owning project')
    if (harness == 'hermes') != ('profile' in target):
        raise ValueError('The lesson does not match the originating Hermes profile')
    if 'profile' in target:
        location = Path(target['profile'])
        _require_profile_location(location)
        profile = _correction_config(path, profile=location)
        if (not _enabled(profile) or not profile.get('auto_import') or profile['root'] != path
                or profile['fingerprint'] != project['fingerprint']):
            raise _CorrectionPaused('The originating Hermes profile is no longer approved')
        _require_background(profile, 'originating Hermes profile')
    if route['rule'] != _portable_rule(route['rule'], path):
        raise ValueError('The project lesson is not portable')

    def check_source():
        source = _source(current_home, target['name'])
        if str(source) != target['path'] or (check_version and tree_hash(source) != target['version']):
            raise ValueError('The originally loaded home skill moved or changed')
        if 'project_link' in target:
            settings = project['skills'].get(target['name'], {})
            if ('linked_target' not in settings or settings.get('source') != target['project_link']
                    or skill_source(project, settings) != source):
                raise ValueError('The original project link to the home skill changed')

    def recheck(*, stable=False, inputs=False, destination=None):
        if stable:
            scopes = (current_home, project, profile) if 'profile' in target else (current_home, project)
            before = _grant_versions(scopes, inputs=inputs)
        _recheck_grant(current_home, 'destination', current=destination)
        _recheck_grant(project, 'originating project')
        if 'profile' in target:
            _recheck_grant(profile, 'originating Hermes profile', profile=location)
        if inputs and (not _matches_policy(current_home, target['home_policy'])
                       or not _matches_policy(project, target['project_policy'])):
            raise _CorrectionPaused('Learning inputs changed during the correction transfer')
        if stable and _grant_versions(scopes, inputs=inputs) != before:
            raise _CorrectionPaused('Learning approval changed during the correction check')

    if after_receipts is None:
        check_source()
        try:
            recheck(stable=True, inputs=before_wake)
        except (EnrollmentUnavailable, OSError, KeyError, TypeError, ValueError) as error:
            raise _CorrectionPaused('Learning approval changed during the source check') from error
    else:
        after_receipts.append((check_source, recheck))
    return current_home, project, recheck


@contextmanager
def _correction_transaction(home, journal, route, harness, grants):
    from scripts.learning import connection

    def approved(*, committing=False):
        try:
            grants(stable=True, inputs=committing)
        except (EnrollmentUnavailable, OSError, KeyError, TypeError, ValueError):
            return False
        return True

    with connection(home, route_grants=grants) as db:
        # Never create a missing source. Both journals must roll back together.
        db.execute('ATTACH DATABASE ? AS project_outbox', (journal.as_uri() + '?mode=rw',))
        db.execute('BEGIN IMMEDIATE')
        # A writer may have delayed BEGIN. Distinguish an interrupted grant
        # from a source or version mismatch that actually needs review.
        guard = WorkerInspection(db, approved)
        guard.check()
        try:
            _check_target(home, route, check_version=True, harness=harness)
        except (OSError, KeyError, TypeError, ValueError):
            guard.check()
            raise

        yield db
        # A reader of either journal can block COMMIT. Recheck all grants on
        # each attempt, including early returns for existing receipts.
        WorkerInspection(db, lambda: approved(committing=True)).commit()


def _forward(home, entry, route, project, *, grants):
    from scripts.learning_after_turn import budget_available, enqueue_observations
    from scripts.learning_observations import write_observation

    target = route['target']
    # Preserve the trusted user directive. Only a fixed, generic request is
    # synthesized for Reflect; the original prompt/answer never leaves its scope.
    details = {'prompt': 'Apply the confirmed reusable rule to the loaded skill.',
               'review_turn': entry['turn'], 'home_route': route}
    journal = project['state'] / 'journal.sqlite'
    if journal.resolve(strict=True) != journal or not journal.is_file():
        raise ValueError('The origin journal no longer matches its enrolled scope')
    with _correction_transaction(home, journal, route, entry['harness'], grants) as db:
        current = db.execute(
            """UPDATE project_outbox.home_lesson_routes SET status='forwarded',reason=NULL
               WHERE witness=? AND status='pending' AND harness=? AND session=? AND turn=?
                 AND source_turn=? AND target=? AND rule=?""",
            tuple(entry[k] for k in ('witness', 'harness', 'session', 'turn', 'source_turn', 'target', 'rule')))
        if not current.rowcount:
            return False
        _schema(db)
        lesson = _identity([target['path'], ' '.join(route['rule'].casefold().split())])
        if not db.execute('INSERT OR IGNORE INTO received_home_lessons VALUES(?,?)',
                          (lesson, entry['witness'])).rowcount:
            original = db.execute('SELECT witness FROM received_home_lessons WHERE lesson=?', (lesson,)).fetchone()
            if not original:
                raise ValueError('The original delivery does not match this rule')
            if original['witness'] == entry['witness']:
                return budget_available(db)
            db.execute("UPDATE project_outbox.home_lesson_routes SET status='duplicate' WHERE witness=?",
                       (entry['witness'],))
            return False
        inserted = write_observation(
            db, entry['harness'], entry['session'], entry['source_turn'], entry['witness'],
            'correction', target['name'], 'home:' + entry['witness'],
            bindings={target['name']: target['version']}, excerpt='Correction: ' + route['rule'], details=details,
        )
        if inserted:
            row = db.execute('SELECT * FROM observations WHERE id=last_insert_rowid()').fetchone()
            allowed = {entry['turn']} if entry['harness'] == 'hermes' else None
            enqueue_observations(db, [row], allowed_hermes_turns=allowed)
        return budget_available(db)


def _pending_corrections(project, *, worker):
    """Scan only the current backlog. Release each read before attaching the outbox."""
    from scripts.learning import connection

    cursor, through = 0, None
    while True:
        with connection(project, worker=worker) as origin:
            if through is None:
                if not origin.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='home_lesson_routes'").fetchone():
                    return
                through = origin.execute('SELECT MAX(rowid) FROM home_lesson_routes').fetchone()[0]
            rows = origin.execute(
                """SELECT rowid,* FROM home_lesson_routes
                   WHERE status='pending' AND rowid>? AND rowid<=? ORDER BY rowid LIMIT ?""",
                (cursor, through, _DISPATCH_LIMIT)).fetchall()
        yield from rows
        if len(rows) < _DISPATCH_LIMIT or rows[-1]['rowid'] == through:
            return
        cursor = rows[-1]['rowid']


def pending_home_delivery(db, project, *, dry_run=False):
    """Check the shared project outbox without claiming any work."""
    if (project.get('scope') != 'project' or project.get('hermes') or project.get('task_profile')
            or not _enabled(project) or not permits(project, 'capture') or not permits(project, 'background')):
        return False
    tables = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('home_task_lessons','home_lesson_routes')")}
    if 'home_task_lessons' in tables and _task_destination(project, scheduled_db=db, dry_run=dry_run):
        return True
    if 'home_lesson_routes' in tables:
        for harness, target, rule in db.execute(
                "SELECT harness,target,rule FROM home_lesson_routes WHERE status='pending'"):
            try:
                target = json.loads(target)
                if 'owner_root' in target or target['project_root'] != str(project['root']):
                    continue
                _check_target(None, {'target': target, 'rule': rule},
                              check_version=True, harness=harness, origin=project)
            except (EnrollmentUnavailable, OSError, KeyError, TypeError, ValueError):
                continue
            return True
    return False


def deliver_home(project, *, lock_fd):
    """A transfer alone must not drain local tasks or wake linked projects."""
    from scripts.learning_scheduler import launch_approved, service_queue_allowed
    from scripts.learning_worker import project_lock

    with project_lock(project, lock_fd):
        if not launch_approved(project, scheduled=True) or not service_queue_allowed(project):
            return
        dispatch(project, worker=True, home_only=True)
    # Never wait for the Home worker while holding the project lock.
    if launch_approved(project, scheduled=True):
        wake_task_destination(project, scheduled=True)


def dispatch(project, *, worker=False, home_only=False):
    from scripts.learning import connection, require_worker_enrollment, wake

    # Only the shared outbox has passed session import and can be verified
    # later by the owner. A profile journal is never a dispatch authority.
    if (project.get('scope') != 'project' or project.get('hermes') or project.get('task_profile')
            or not permits(project, 'capture') or not permits(project, 'background')):
        return
    remaining = _DISPATCH_LIMIT
    paused = set()
    entries = _pending_corrections(project, worker=worker)
    while remaining:
        entry = next(entries, None)
        if entry is None:
            return
        remaining -= 1
        try:
            target = json.loads(entry['target'])
            if home_only and isinstance(target, dict) and 'owner_root' in target:
                remaining += 1
                continue
            if not isinstance(target, dict) or target.get('project_root') != str(project['root']):
                raise ValueError('The lesson does not match the originating project')
            owner_root = target.get('owner_root')
            key = (entry['harness'], owner_root, target.get('profile'), target['project_policy'], target['home_policy'])
            if key in paused:
                remaining += 1
                continue
            route = {'id': entry['witness'], 'target': target, 'rule': entry['rule']}
            if not owner_root and not _enabled(project):
                raise _CorrectionPaused('Destination Learning is no longer approved')
            home, _, recheck = _check_target(None, route, check_version=True, harness=entry['harness'], origin=project)
            should_wake = _forward(home, entry, route, project, grants=recheck)
        except (InspectionStopped, _CorrectionPaused):
            # A stalled destination must not suppress independent local work.
            # A completed turn has already recorded the authorized capture.
            try:
                require_worker_enrollment(project)
            except InspectionStopped:
                if worker:
                    raise
                return
            # A paused route must not fill the batch and hide approved work.
            # Remember only denials of this grant set, for this dispatch.
            paused.add(key)
            remaining += 1
            continue
        except sqlite3.OperationalError:
            # Leave it pending. The next completed turn or worker can retry.
            continue
        except (OSError, KeyError, TypeError, ValueError) as error:
            previous, status, reason = 'pending', 'needs_review', str(error)
        else:
            if not should_wake:
                continue
            try:
                _check_target(home, route, check_version=True, harness=entry['harness'], before_wake=True)
            except (OSError, KeyError, TypeError, ValueError):
                previous = status = 'forwarded'
                reason = 'Delivered. Skipped worker wake because approval or the skill changed.'
            else:
                if home_only:
                    # The correction is durable. Let Home apply its own schedule
                    # instead of waking an unrelated item at the head of its queue.
                    from scripts.learning_scheduler import start

                    start(home)
                else:
                    wake(home)
                continue
        with connection(project, worker=worker) as origin:
            origin.execute('UPDATE home_lesson_routes SET status=?,reason=? WHERE witness=? AND status=? AND target=?',
                           (status, reason, entry['witness'], previous, entry['target']))


def validate_routes(home, rows, *, check_version=True):
    """Revalidate both current permissions and the durable outbox before writes."""
    after_receipts = []
    grants = {}
    for row in rows:
        detail = json.loads(row['details'])
        if row['kind'] == TASK_KIND or row['independent'].startswith(TASK_PREFIX) or 'home_inference' in detail:
            if not isinstance(detail.get('home_inference'), dict):
                raise ValueError('The inferred Home lesson is missing its original route')
            route = detail['home_inference']
            check = _validate_task_observation(home, row, route, check_version=check_version)
            grants[route['target']['project_root'], None] = check
            continue
        meta = detail.get('home_route')
        if not meta:
            if row['independent'].startswith('home:'):
                raise ValueError('The home lesson is missing its original route')
            continue
        if row['independent'] != 'home:' + meta['id'] or row['excerpt'] != 'Correction: ' + meta['rule']:
            raise ValueError('The home lesson no longer matches its original route')
        target = meta['target']
        if row['skill'] != target['name'] or row['version'] != target['version']:
            raise ValueError('The home lesson no longer matches the loaded skill')
        _, origin, check = _check_target(home, meta, check_version=check_version, harness=row['harness'],
                                         after_receipts=after_receipts)
        grants[target['project_root'], target.get('profile')] = check
        journal = origin['state'] / 'journal.sqlite'
        if journal.resolve(strict=True) != journal:
            raise ValueError('The origin journal no longer matches its enrolled scope')
        with closing(sqlite3.connect(journal.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
            exported = db.execute(
                "SELECT target,rule,harness,session,source_turn,status FROM home_lesson_routes WHERE witness=?",
                (meta['id'],)).fetchone()
        if (not exported or json.loads(exported[0]) != target or exported[1:5] != (
                meta['rule'], row['harness'], row['session'], row['turn'])
                or exported[5] not in {'pending', 'forwarded'}):
            raise ValueError('The originating project did not authorize this exact home lesson')
    # A receipt read may have waited for a writer in any of the origin journals.
    for check_source, _ in after_receipts:
        check_source()
    for _, recheck in after_receipts:
        recheck()
    return grants


def guard_routes(home, rows, *, check_version=True):
    """Keep the original outbox and all participating scopes bound to each call."""
    from scripts.learning_timing_background import require_route_grants
    from scripts.runtime import ModelLaunchDenied, guard_model_input

    grants = validate_routes(home, rows, check_version=check_version)
    routed = [row for row in rows if row['independent'].startswith(('home:', TASK_PREFIX))]
    if not routed:
        return False
    require_route_grants(grants)

    def recheck(_prompt):
        try:
            validate_routes(home, routed, check_version=check_version)
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as error:
            raise ModelLaunchDenied('Home lesson approval changed before model launch') from error

    guard_model_input(recheck)
    return True


def route_status(db):
    _schema(db)
    return [dict(row) for row in db.execute(
        'SELECT witness, harness, session, turn, status, reason FROM home_lesson_routes ORDER BY rowid DESC LIMIT 20')]
