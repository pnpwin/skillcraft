"""Route attributable, portable project corrections to an enrolled home skill."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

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


def _policy_identity(config):
    from scripts.learning_automation import automation_approval

    approved = config.get('automation_inputs')
    if automation_approval(config) != approved:
        raise ValueError('Learning inputs changed since approval')
    return _identity([config['fingerprint'], config.get('approval'), approved])


def home_configuration(config):
    from scripts.learning import config_for

    if config.get('scope') != 'project' or not _enabled(config):
        return None
    try:
        home = config_for(Path.home(), trusted_internal=True)
    except (OSError, KeyError, TypeError, ValueError):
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
    db.execute('INSERT OR IGNORE INTO home_lesson_routes VALUES(?,?,?,?,?,?,?,?,?)',
               (_identity([str(config['root']), harness, session, turn, source_turn]), harness,
                session, turn, source_turn, original['target'], rule,
                'pending' if rule else 'needs_review', reason))
    return True


def import_profile_routes(db, profile_db, session):
    """Copy the minimized outbox after the native Hermes import was authorized."""
    if not profile_db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='home_lesson_routes'").fetchone():
        return
    _schema(db)
    entries = profile_db.execute(
        """SELECT r.* FROM home_lesson_routes r
           JOIN hermes_activity_turns t ON t.session=r.session AND t.turn=r.turn
           WHERE r.session=?""", (session,))
    db.executemany('INSERT OR IGNORE INTO home_lesson_routes VALUES(?,?,?,?,?,?,?,?,?)',
                   (tuple(row) for row in entries))


def _check_target(home, route, *, check_version):
    from scripts.learning import config_for, skill_source
    from scripts.utils import tree_hash

    target = route['target']
    owner_path = Path(target['owner_root']) if 'owner_root' in target else Path.home().resolve()
    current_home = config_for(owner_path, trusted_internal=True)
    if (not _enabled(current_home) or current_home['root'] != home['root']
            or current_home['root'] != owner_path or current_home['scope'] != ('project' if 'owner_root' in target else 'home')
            or _policy_identity(current_home) != target['home_policy']):
        raise ValueError('Destination Learning approval changed before the lesson could be used')
    path = Path(target['project_root'])
    project = config_for(path, trusted_internal=True)
    if (not _enabled(project) or project['scope'] != 'project' or project['root'] != path
            or _policy_identity(project) != target['project_policy']):
        raise ValueError('Project Learning approval changed before the home lesson could be used')
    if 'owner_root' in target and (owner_path == path or 'project_link' not in target):
        raise ValueError('A cross-project lesson requires an approved link to its owning project')
    if 'profile' in target:
        profile = config_for(path, hermes_home=Path(target['profile']), trusted_internal=True)
        if not _enabled(profile) or not profile.get('auto_import'):
            raise ValueError('The originating Hermes profile is no longer approved')
    source = _source(current_home, target['name'])
    if str(source) != target['path'] or (check_version and tree_hash(source) != target['version']):
        raise ValueError('The originally loaded home skill moved or changed')
    if 'project_link' in target:
        settings = project['skills'].get(target['name'], {})
        if ('linked_target' not in settings or settings.get('source') != target['project_link']
                or skill_source(project, settings) != source):
            raise ValueError('The original project link to the home skill changed')
    if route['rule'] != _portable_rule(route['rule'], path):
        raise ValueError('The project lesson is not portable')
    return project


def _forward(home, entry, route):
    from scripts.learning import connection
    from scripts.learning_after_turn import budget_available, enqueue_observations
    from scripts.learning_observations import write_observation

    target = route['target']
    # Preserve the trusted user directive. Only a fixed, generic request is
    # synthesized for Reflect; the original prompt/answer never leaves its scope.
    details = {'prompt': 'Apply the confirmed reusable rule to the loaded skill.',
               'review_turn': entry['turn'], 'home_route': route}
    with connection(home) as db:
        _schema(db)
        lesson = _identity([target['path'], ' '.join(route['rule'].casefold().split())])
        if not db.execute('INSERT OR IGNORE INTO received_home_lessons VALUES(?,?)',
                          (lesson, entry['witness'])).rowcount:
            original = db.execute('SELECT witness FROM received_home_lessons WHERE lesson=?', (lesson,)).fetchone()
            return ('forwarded' if original['witness'] == entry['witness'] else 'duplicate'), budget_available(db)
        inserted = write_observation(
            db, entry['harness'], entry['session'], entry['source_turn'], entry['witness'],
            'correction', target['name'], 'home:' + entry['witness'],
            bindings={target['name']: target['version']}, excerpt='Correction: ' + route['rule'], details=details,
        )
        if inserted:
            row = db.execute('SELECT * FROM observations WHERE id=last_insert_rowid()').fetchone()
            allowed = {entry['turn']} if entry['harness'] == 'hermes' else None
            enqueue_observations(db, [row], allowed_hermes_turns=allowed)
        return 'forwarded', budget_available(db)


def dispatch(project):
    from scripts.learning import config_for, connection, wake

    if project.get('scope') != 'project':
        return
    with connection(project) as origin:
        if not origin.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='home_lesson_routes'").fetchone():
            return
        entries = origin.execute(
            "SELECT * FROM home_lesson_routes WHERE status='pending' ORDER BY rowid LIMIT 20").fetchall()
    for entry in entries:
        route = {'id': entry['witness'], 'target': json.loads(entry['target']), 'rule': entry['rule']}
        try:
            owner_root = route['target'].get('owner_root')
            home = (config_for(Path(owner_root), trusted_internal=True) if owner_root else home_configuration(project))
            if home is None:
                raise ValueError('Destination Learning is no longer approved')
            _check_target(home, route, check_version=True)
            status, should_wake = _forward(home, entry, route)
        except sqlite3.OperationalError:
            # Leave it pending. The next completed turn or worker can retry.
            continue
        except (OSError, KeyError, TypeError, ValueError) as error:
            status, reason = 'needs_review', str(error)
        else:
            reason = None
            if should_wake and status == 'forwarded':
                wake(home)
        with connection(project) as origin:
            origin.execute('UPDATE home_lesson_routes SET status=?,reason=? WHERE witness=? AND status=\'pending\'',
                           (status, reason, entry['witness']))


def validate_routes(home, rows, *, check_version=True):
    """Revalidate both current permissions and the durable outbox before writes."""
    for row in rows:
        meta = json.loads(row['details']).get('home_route')
        if not meta:
            if row['independent'].startswith('home:'):
                raise ValueError('The home lesson is missing its original route')
            continue
        if row['independent'] != 'home:' + meta['id'] or row['excerpt'] != 'Correction: ' + meta['rule']:
            raise ValueError('The home lesson no longer matches its original route')
        target = meta['target']
        if row['skill'] != target['name'] or row['version'] != target['version']:
            raise ValueError('The home lesson no longer matches the loaded skill')
        origin = _check_target(home, meta, check_version=check_version)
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


def route_status(db):
    _schema(db)
    return [dict(row) for row in db.execute(
        'SELECT witness, harness, session, turn, status, reason FROM home_lesson_routes ORDER BY rowid DESC LIMIT 20')]
