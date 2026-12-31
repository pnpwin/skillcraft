#!/usr/bin/env python3
"""Opt-in, local experience collection for SkillCraft."""
import argparse
from contextlib import closing, contextmanager, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import sqlite3
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if __name__ == '__main__':
    from scripts.python_runtime import require_supported

    require_supported()

from scripts.harness import HARNESSES
from scripts.learning_defaults import PROJECT_MARKERS
from scripts.learning_editable import EDITABLE_DEFAULTS_APPROVAL_VERSION, effective_editable
from scripts.learning_scheduler_registry import ProjectChanged, bind_project, project_identity
from scripts.utils import EXCLUDED, digest, read_json, safe_id, tree_hash

CONFIG = Path('.skillcraft/learning.json')
INTERNAL = 'SKILLCRAFT_LEARNING_INTERNAL'
MESSAGE_INTERVAL = 15
MODEL_STEP_INTERVAL = 15
ACTIVITY_INTERVAL = 10
VERDICTS = {'success', 'failure', 'correction'}
AUTOMATION_APPROVAL_REQUIRED = {
    'status': 'approval_required',
    'reason': 'Run enable from the project or home root to approve scheduled Learning',
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    harness TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
    role TEXT NOT NULL, bindings TEXT NOT NULL, diagnostic TEXT, case_key TEXT, excerpt TEXT,
    UNIQUE(harness, session, turn, role)
);
CREATE TABLE IF NOT EXISTS history_message_profiles (
    seq INTEGER PRIMARY KEY, profile TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS history_profile_removed AFTER DELETE ON messages BEGIN
    DELETE FROM history_message_profiles WHERE seq=OLD.seq;
END;
CREATE TABLE IF NOT EXISTS opencode_exclusions (witness TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS pending_feedback (
    harness TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
    target TEXT NOT NULL, text TEXT NOT NULL, PRIMARY KEY(harness, session, turn)
);
CREATE TABLE IF NOT EXISTS model_steps (
    harness TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
    steps INTEGER NOT NULL, PRIMARY KEY(harness, session, turn)
);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT, witness TEXT NOT NULL UNIQUE,
    skill TEXT NOT NULL, version TEXT NOT NULL, origin TEXT NOT NULL,
    harness TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
    independent TEXT NOT NULL, case_id TEXT, kind TEXT NOT NULL, note TEXT NOT NULL,
    reproducible INTEGER NOT NULL DEFAULT 0, consumed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS baseline_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace TEXT NOT NULL, run_id TEXT NOT NULL, review_id TEXT NOT NULL,
    harness TEXT NOT NULL, skill TEXT NOT NULL, case_id TEXT NOT NULL, note TEXT NOT NULL,
    UNIQUE(review_id, note)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    witness TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS activity_checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT, witness TEXT NOT NULL UNIQUE,
    messages INTEGER NOT NULL, completed_turns INTEGER NOT NULL, tool_calls INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS activity_state (
    id INTEGER PRIMARY KEY CHECK(id=1), messages INTEGER NOT NULL DEFAULT 0,
    completed_turns INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0,
    checkpoint_messages INTEGER NOT NULL DEFAULT 0,
    checkpoint_turns INTEGER NOT NULL DEFAULT 0,
    checkpoint_tools INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS hermes_activity_turns (
    session TEXT NOT NULL, turn TEXT NOT NULL, tool_calls INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(session,turn)
);
CREATE TABLE IF NOT EXISTS revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, checkpoint INTEGER NOT NULL,
    skill TEXT NOT NULL, version TEXT NOT NULL, status TEXT NOT NULL,
    path TEXT NOT NULL, UNIQUE(checkpoint, skill)
);
"""

# Require a recognizable first-person confirmation, report of failure, or correction.
# Other chat text is left unclassified. The checkout can still accept explicit HTML verdicts.
CORRECTION = re.compile(
    r'^(?:исправь(?:те)?\b|исправление\s*:|поправка\s*:|нужно\s+исправить\b|'
    r'fix\b|correction\s*:|should have\b)', re.I)
FAILURE = re.compile(
    r'^(?:не\s+(?:работает|сработало)\b|ошибка\b|результат\s+неверный\b|'
    r'it\s+(?:fails|does not work|doesn.t work)\b|incorrect\b|failed\b)', re.I)
SUCCESS = re.compile(
    r'^(?:подтверждаю\b|проверил(?:а)?[,:]?\s+(?:всё\s+)?работает\b|'
    r'вс[её]\s+работает\b|сработало(?:[.!\s]|$)|'
    r'(?:i\s+)?(?:confirmed|verified)[,:]?\s+(?:it\s+)?(?:works|works correctly)\b|'
    r'(?:i\s+)?(?:confirmed|verified)[,:]?\s+(?:that\s+)?(?:this|the)\s+(?:result|output)\s+is\s+correct'
    r'(?=[.!](?:\s|$)|$)|'
    r'it works(?:[.!\s]|$))', re.I)
CASE_TAG = re.compile(r'\[skillcraft-case:([a-zA-Z0-9_-]+)\]')
SECRET = re.compile(
    r'-----BEGIN [^-\n]+ PRIVATE KEY-----[\s\S]*?(?:-----END [^-\n]+ PRIVATE KEY-----|$)'
    r'|\b(?:sk-[a-zA-Z0-9_-]{8,}|gh[pousr]_[a-zA-Z0-9_]{8,}|github_pat_[a-zA-Z0-9_]{8,}|AKIA[0-9A-Z]{16})\b'
    r'|\bbearer\s+[^\s,;]+'
    r'|\b([a-z][a-z0-9+.-]*://)[^\s/@]+@'
    r'''|\b(?:api[_ -]?key|pass(?:word)?|(?:access[_ -]?)?token|secret)["']?\s*[:=]\s*'''
    r'''(?:"[^"\n]*"|'[^'\n]*'|[^\s,;]+)''', re.I)


def sanitize(text, *, limit=1200):
    return SECRET.sub('[redacted]', text.strip())[:limit]


def revision_reason(reason):
    """Summarize a saved report without disclosing its exception text."""
    if not isinstance(reason, str) or not reason:
        return None
    for prefix, label in (
        ('Evidence does not meet', 'Insufficient independent training evidence'),
        ('Fixture changed', 'Evaluation fixture changed'),
        ('Validation settings are unchanged', 'The saved candidate already used these validation settings'),
        ('Manual validation retry requires', 'A matching verified proposal is required for validation retry'),
    ):
        if reason.startswith(prefix):
            return label
    return 'See the local revision report for details'


def prompt_key(text, *, limit=1200):
    normalized = re.sub(r'\W+', ' ', sanitize(text, limit=limit).casefold()).strip()
    return sha256(normalized.encode()).hexdigest() if normalized else None


def classify(text):
    text = text.strip()
    if not text or '?' in text.splitlines()[0]:
        return None
    text = re.sub(r'^(?:да[,:]?|это|теперь|yes[,]?)\s+', '', text, flags=re.I)
    if re.match(r'^(?:подтверждаю|confirmed)\b.*(?:не работает|неверн|does not work|doesn.t work|incorrect)', text, re.I):
        return 'failure'
    return next((kind for kind, pattern in [('correction', CORRECTION), ('failure', FAILURE), ('success', SUCCESS)]
                 if pattern.match(text)), None)


def relative_path(value):
    if not isinstance(value, str) or not value or '\\' in value:
        raise ValueError('Local paths must be nonempty, project-relative strings')
    parts = PurePosixPath(value)
    if parts.is_absolute() or '..' in parts.parts or '.git' in parts.parts or not parts.parts:
        raise ValueError(f'Path escapes project: {value}')
    return parts


def local_path(root, value, *, directory=False):
    parts = relative_path(value)
    path = root
    for part in parts.parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f'Symlinks are not allowed: {value}')
    if directory and not path.is_dir():
        raise ValueError(f'Missing skill directory: {value}')
    return path


def configured_linked_roots(raw, selection):
    values = raw.get('linked_skill_roots', [])
    if selection != 'all' and 'linked_skill_roots' in raw:
        raise ValueError('linked_skill_roots requires selection all')
    if not isinstance(values, list):
        raise ValueError('linked_skill_roots must be a list of absolute source directories')
    roots = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError('linked_skill_roots must contain absolute source directories')
        path = Path(value)
        if not path.is_absolute() or '..' in path.parts:
            raise ValueError('linked_skill_roots must contain absolute source directories')
        roots.append(path)
    return tuple(dict.fromkeys(roots))


def approved_link_target(root, source, linked_roots, *, recheck=None):
    from scripts.learning_selection import linked_skill_target

    relative = relative_path(source)
    parent = local_path(root, relative.parent.as_posix(), directory=True)
    return linked_skill_target(parent / relative.name, linked_roots, recheck=recheck)


def skill_source(config, settings):
    """Resolve a selected source against the same approved target at use time."""
    source = settings['source']
    if 'linked_target' not in settings:
        return local_path(config['root'], source, directory=True)
    target = approved_link_target(config['root'], source, config.get('linked_skill_roots', ()))
    if target is None or str(target) != settings['linked_target']:
        raise ValueError(f'The linked skill source changed or is no longer allowed: {source}')
    return target


def approved_skill_sources(config, *, recheck=None):
    """Yield current local Learning targets independently of A/B dataset approval."""
    for name, settings in config.get('skills', {}).items():
        if name in config.get('excluded_skills', ()) or 'linked_target' in settings:
            continue
        if recheck is not None:
            recheck()
        try:
            source = skill_source(config, settings)
            manifest = source / 'SKILL.md'
            if not manifest.is_symlink() and manifest.is_file():
                # tree_hash rejects links anywhere inside a package too.
                yield name, (str(source), tree_hash(source, recheck=recheck))
        except (OSError, KeyError, TypeError, ValueError, RuntimeError):
            continue


def scheduled_source_allowed(config, name, settings):
    """Linked discovery alone never authorizes scheduled revisions."""
    if 'linked_target' not in settings:
        return True
    from scripts.learning_linked_publication import source_grant

    grant = source_grant(settings)
    approvals = config.get('linked_publication_approval')
    return bool(grant and isinstance(approvals, dict) and approvals.get(name) == grant)


def archive_protection(settings):
    value = settings.get('protect_from_archive', False)
    if type(value) is not bool:
        raise ValueError('protect_from_archive must be boolean')
    return value


def selected_skills(root, raw, scope, selection, linked_roots=(), *, hermes_home=None, recheck=None,
                    owner_exclusions=(), excluded_sources=None, discovery_gaps=None):
    from scripts.learning_linked_publication import AUTO_APPLY, validate_policy

    overrides = raw.get('skills', {})
    if selection not in ('explicit', 'all') or not isinstance(overrides, dict):
        raise ValueError('Expected selection explicit or all and a skills object')
    for name, settings in overrides.items():
        if name != safe_id(name) or not isinstance(settings, dict):
            raise ValueError('Expected a skill ID and settings object')
        archive_protection(settings)
        if 'linked_target' in settings:
            raise ValueError('linked_target is resolved from an approved directory')
        if 'linked_publication' in settings:
            if selection != 'all' or scope != 'project':
                raise ValueError('linked_publication requires project scope and selection all')
            validate_policy(settings['linked_publication'])
    if selection == 'explicit':
        if not overrides:
            raise ValueError('Learning requires explicitly selected skills')
        if 'exclude' in raw or 'defaults' in raw:
            raise ValueError('exclude and defaults require selection all')
        active = {}
        for name, settings in overrides.items():
            source = local_path(root, settings.get('source'))
            if source.name == name and not source.exists():
                from scripts.learning_curator import archived_skill_source

                if recheck is not None:
                    recheck()
                if archived_skill_source(root, name, source.relative_to(root).as_posix()):
                    continue
            if not source.is_dir():
                raise ValueError(f"Missing skill directory: {settings.get('source')}")
            if source.name != name or not (source / 'SKILL.md').is_file() or (source / 'SKILL.md').is_symlink():
                raise ValueError(f'Invalid source for {name}')
            if source == Path(__file__).resolve().parents[1]:
                raise ValueError('The running SkillCraft installation cannot be its own update target')
            active[name] = settings
        return active

    from scripts.learning_selection import discover_skill_sources

    exclude = raw.get('exclude', [])
    if not isinstance(exclude, list) or any(not isinstance(name, str) or name != safe_id(name) for name in exclude):
        raise ValueError('exclude must contain exact skill IDs')
    defaults = raw.get('defaults', {})
    if not isinstance(defaults, dict) or {'source', 'linked_target', 'linked_publication'} & defaults.keys():
        raise ValueError('defaults must be a skills settings object without a source')
    archive_protection(defaults)
    pins = {name: relative_path(settings['source']).as_posix() for name, settings in overrides.items()
            if 'source' in settings}
    result = {}
    excluded = set(exclude).union(owner_exclusions)
    running_skill = Path(__file__).resolve().parents[1]
    discovered, gaps = discover_skill_sources(
        root, scope=scope, linked_skill_roots=linked_roots, hermes_home=hermes_home, recheck=recheck,
    )
    unresolved = {gap.name for gap in gaps}
    if discovery_gaps is not None and gaps:
        discovery_gaps.update(paths=gaps, pins=pins)
    for name, paths in discovered.items():
        if name in excluded:
            if excluded_sources is None:
                continue
        elif name not in pins and (name in unresolved or None in unresolved):
            continue
        override = overrides.get(name, {})
        candidates = {}
        for path, target in paths.items():
            if name in pins and pins[name] != path:
                continue
            linked = target != root / path
            if target != running_skill and (target not in candidates or not linked):
                candidates[target] = (path, linked)
        if len(candidates) != 1:
            continue
        target, (source, linked) = next(iter(candidates.items()))
        # A disappearing or retargeted alias cannot turn another candidate
        # into the sole match. Resolve uniqueness before rechecking the winner.
        try:
            if linked:
                verified = approved_link_target(root, source, linked_roots, recheck=recheck) == target
            else:
                verified = stat.S_ISDIR(target.lstat().st_mode)
        except (OSError, ValueError):
            verified = False
        if not verified:
            if discovery_gaps is not None:
                # The exact earlier path can reject capture, never authorize use.
                discovery_gaps.setdefault('unverified', set()).add(target)
            continue
        settings = {**defaults, **override, 'source': source}
        publication = settings.get('linked_publication')
        if publication and (not linked or publication['target'] != str(target)):
            continue
        if linked:
            settings['linked_target'] = str(target)
            if not publication or publication['mode'] != AUTO_APPLY:
                settings['auto_apply'] = False
        for field in ('train', 'holdout'):
            if field in defaults and field not in override:
                pattern = defaults[field]
                if not isinstance(pattern, str):
                    raise ValueError(f'defaults.{field} must be a project-relative path')
                settings[field] = pattern.replace('{skill}', name)
        if name in excluded:
            # Keep a readable receipt for rejecting an excluded turn, even
            # when uncertainty elsewhere prevents selecting it for Learning.
            excluded_sources[name] = settings
        else:
            result[name] = settings
    return result


def has_project_boundary(directory, home):
    for parent in (directory, *directory.parents):
        if parent == home:
            return False
        if parent.is_mount() or any((parent / marker).exists() or (parent / marker).is_symlink()
                                    for marker in PROJECT_MARKERS):
            return True
    return False


def read_regular(path, *, dir_fd=None, max_bytes=None, missing_ok=True):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) |
                     getattr(os, 'O_NONBLOCK', 0), dir_fd=dir_fd)
    except FileNotFoundError:
        if not missing_ok:
            raise
        return None
    # Whole snapshots are read once. Keep buffering for bounded reads, where
    # one short raw read could hide bytes beyond the limit.
    with os.fdopen(fd, 'rb', buffering=0 if max_bytes is None else -1) as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f'Learning file must be a regular file: {path}')
        contents = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
        if max_bytes is not None and len(contents) > max_bytes:
            return None
        return contents, stat.S_IMODE(metadata.st_mode)


def read_learning_config(root):
    try:
        fd = os.open(root / CONFIG.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) |
                     getattr(os, 'O_NOFOLLOW', 0))
    except FileNotFoundError:
        return None
    try:
        return read_regular(CONFIG.name, dir_fd=fd)
    finally:
        os.close(fd)


def learning_state(root, hermes_home=None):
    state_root = (hermes_home / 'skillcraft/learning' if hermes_home is not None
                  else Path.home() / '.local/share/skillcraft/learning')
    return state_root / sha256(str(root).encode()).hexdigest()


def matching_marker(contents, fingerprint, *, for_recovery=False):
    if contents is None:
        return None
    raw = contents[0].decode('utf-8')
    try:
        value = json.loads(raw)
    except ValueError:
        value = raw
    if isinstance(value, dict) and value.get('config_sha256') == fingerprint:
        return value
    # Legacy markers authorize collection without model approval.
    if isinstance(value, str) and value.strip() == fingerprint:
        return {'config_sha256': fingerprint}
    if for_recovery:
        # A different valid fingerprint is a withdrawal. A partial write is inconclusive.
        saved = value.get('config_sha256') if isinstance(value, dict) else value
        if not isinstance(saved, str) or not re.fullmatch(r'[0-9a-f]{64}', saved.strip()):
            raise ValueError('The Learning approval marker is incomplete')
    return None


def discovery_hermes_home(root, raw, scope, selection, active_profile):
    configured = None
    if 'hermes_skill_home' in raw:
        if scope != 'home' or selection != 'all':
            raise ValueError('hermes_skill_home requires scope home and selection all')
        try:
            configured = local_path(root, raw['hermes_skill_home'])
        except ValueError as error:
            raise ValueError('hermes_skill_home must be a home-relative path without symlinks') from error
    return active_profile if active_profile is not None else configured


def learning_policy_source(path, *, allow_defaults, hermes_home=None):
    # A policy at the requested root always wins. Clock checks normally
    # start at that root, so avoid constructing ancestors for every read.
    snapshot = read_learning_config(path)
    if snapshot is not None:
        return path, snapshot, False
    home = Path.home().resolve()
    authored = None
    for root in path.parents:
        snapshot = read_learning_config(root)
        if snapshot is not None:
            authored = (root, snapshot, False)
            break
    if allow_defaults and path.is_dir() and (authored is None or authored[0] == home):
        from scripts.learning_defaults import default_snapshot, native_root

        root = native_root(path)
        if root != home or authored is None:
            snapshot = default_snapshot(root, hermes_home=hermes_home)
            if snapshot is not None:
                return root, snapshot, True
    return authored


def config_for(project, *, enrolling=False, trusted_internal=False, hermes_home=None, _clock_only=False,
               _recheck=None, _for_recovery=False):
    if os.environ.get(INTERNAL) == '1' and not trusted_internal:
        return None
    path = Path(project).resolve()
    source = learning_policy_source(path, allow_defaults=not enrolling, hermes_home=hermes_home)
    if source is not None:
        root, snapshot, managed = source
        from scripts.learning_defaults import preferences

        state = learning_state(root, hermes_home)
        project_id = project_identity(root, state=state)
        owner_preferences = {} if enrolling else preferences()
        # A local opt-out can suspend an existing grant, never create one.
        continuous_disabled = owner_preferences.get('continuous_learning') is False
        owner_options = {} if managed else owner_preferences
        if owner_options.get('enabled') is False:
            return None
        contents, _ = snapshot
        authored_hash = sha256(contents).hexdigest()
        fingerprint = authored_hash
        if owner_options.get('exclude'):
            effective = [authored_hash, sorted(set(owner_options['exclude']))]
            fingerprint = sha256(json.dumps(effective).encode()).hexdigest()
        raw = json.loads(contents)
        if not isinstance(raw, dict) or raw.get('schema_version') != 1:
            raise ValueError('Expected learning config schema_version 1')
        if raw.get('enabled') is not True:
            return None
        scope = raw.get('scope', 'project')
        if scope not in ('project', 'home'):
            raise ValueError('Learning scope must be project or home')
        if scope == 'home':
            if root != Path.home().resolve():
                raise ValueError('Home learning must be configured in the home directory')
            if path != root and has_project_boundary(path, root):
                return None
        sources = raw.get('sources', ['sessions', 'evals'])
        if not isinstance(sources, list) or any(x not in {'sessions', 'evals'} for x in sources):
            raise ValueError('Learning sources must be sessions and/or evals')
        approval = None
        automation_inputs = None
        activity_v1 = None
        continuous_v1 = False
        followup_grant = None
        linked_publication_approval = None
        auto_import = False
        if managed:
            # Keep archive-only preferences outside the managed journal fingerprint.
            raw['skills'] = owner_preferences.get('skills', {})
            # Use current defaults after verifying the managed v1 fingerprint.
            raw['automation'].pop('interval_days', None)
            raw['automation'].pop('max_candidates_per_batch', None)
            continuous_v1 = raw.get('_continuous_v1') is True
            from scripts.learning_automation import (
                AUTOMATIC_CONTINUOUS, AUTOMATIC_PERIODIC, automation_approval, parse_automation,
            )

            if raw.get('_continuous_mutations_v1') is True:
                raw['automation']['continuous_learning'] = dict(AUTOMATIC_CONTINUOUS)
                raw['automation']['periodic_review'] = dict(AUTOMATIC_PERIODIC)
            elif continuous_v1:
                raw['automation']['periodic_review'].update(interval_days=7, max_skills_per_batch=10)

            raw['automation']['periodic_review'].update(owner_preferences.get('periodic_review', {}))
            approval = {}
            automation_inputs = automation_approval({'root': root, 'automation': parse_automation(raw)})
            activity_v1 = True
            editable_defaults_approved = True
            auto_import = hermes_home is not None
        elif not enrolling:
            try:
                marker = matching_marker(read_regular(state / 'enabled'), authored_hash, for_recovery=_for_recovery)
            except OSError as error:
                from scripts.learning_scheduler_registry import enrollment_error

                enrollment_error(error)
                return None
            except (ValueError, TypeError) as error:
                if _for_recovery:
                    from scripts.learning_scheduler_registry import EnrollmentUnavailable

                    raise EnrollmentUnavailable from error
                return None
            if marker is None:
                return None
            approval = marker.get('validation')
            automation_inputs = marker.get('automation')
            followup_grant = marker.get('followup_grant')
            linked_publication_approval = marker.get('linked_publication')
            continuous_v1 = marker.get('continuous_v1') is True
            activity_v1 = True if marker.get('activity_v1') is True else None
            auto_import = hermes_home is not None and marker.get('auto_import') is True
            editable_defaults_approved = (
                hermes_home is None
                and marker.get('editable_defaults') == EDITABLE_DEFAULTS_APPROVAL_VERSION
            )
        else:
            editable_defaults_approved = False
        from scripts.learning_automation import selection_mode

        selection = selection_mode(raw)
        linked_roots = configured_linked_roots(raw, selection)
        discovery_home = discovery_hermes_home(root, raw, scope, selection, hermes_home)
        if managed and raw.get('_managed_hermes_profile') is not None:
            discovery_home = Path(raw['_managed_hermes_profile'])
        # A scheduler clock recheck needs the current policy and approval marker,
        # never a skill inventory. Do not traverse skill trees under writer locks.
        excluded_sources = {}
        discovery_gaps = {}
        owner_exclusions = owner_options.get('exclude', [])
        skills = {} if _clock_only else selected_skills(
            root, raw, scope, selection, linked_roots, hermes_home=discovery_home, recheck=_recheck,
            owner_exclusions=owner_exclusions, excluded_sources=excluded_sources, discovery_gaps=discovery_gaps)
        excluded = list(dict.fromkeys((*raw.get('exclude', []), *owner_exclusions)))
        if selection == 'explicit':
            for name in excluded:
                if name in skills:
                    excluded_sources[name] = skills.pop(name)
        if editable_defaults_approved:
            for settings in skills.values():
                editable = effective_editable(settings, defaults_approved=True)
                if editable is not None:
                    settings['editable'] = editable
        from scripts.learning_automation import apply_permissions, parse_automation
        # Profile-local Hermes markers authorize collection only. The shared
        # worker must see the automation section of a current owner approval.
        explicit_review = raw.get('automation', {}).get('periodic_review') if isinstance(raw.get('automation'), dict) else None
        needs_automation_approval = (
            'automation' in raw and not enrolling and hermes_home is None
            and not (isinstance(automation_inputs, dict)
                     and isinstance(automation_inputs.get('cases'), dict)
                     and 'binary' in automation_inputs
                     and (automation_inputs['binary'] is None or isinstance(automation_inputs['binary'], dict))
                     and (explicit_review is None
                          or (isinstance(explicit_review, dict) and explicit_review.get('enabled') is False)
                          or isinstance(automation_inputs.get('periodic_review'), dict)))
        )
        automation = None if needs_automation_approval else parse_automation(raw)
        if (activity_v1 is True
                and (automation is None or automation.get('reflect') is not True)):
            activity_v1 = None
        return apply_permissions({'root': root, 'state': state, 'skills': skills, 'sources': sources,
                '_project_identity': project_id,
                'scope': scope, 'selection': selection, 'linked_skill_roots': linked_roots,
                'fingerprint': fingerprint, 'approval': approval, 'hermes': hermes_home is not None,
                'followup_grant': followup_grant,
                'linked_publication_approval': linked_publication_approval,
                'authored_fingerprint': authored_hash if not managed else None,
                'hermes_skill_home': discovery_home, 'auto_import': auto_import,
                'automation': automation, 'automation_inputs': automation_inputs,
                'activity_v1': activity_v1, 'managed_defaults': managed,
                'continuous_v1': continuous_v1 and bool(activity_v1) and not continuous_disabled,
                'continuous_disabled': continuous_disabled,
                'periodic_inherited': bool(automation and automation.get('periodic_review') and explicit_review is None),
                'default_reflect_interval': bool((automation or {}).get('reflect')
                                                 and 'interval_days' not in raw['automation']),
                'default_candidate_limit': bool(automation and 'max_candidates_per_batch' not in raw['automation']),
                'automation_needs_approval': needs_automation_approval,
                'excluded_skills': excluded, 'excluded_sources': excluded_sources, 'discovery_gaps': discovery_gaps}, raw)
    return None


def dataset_snapshot(path):
    from scripts.utils import parse_evals
    contents = path.read_bytes()
    data = json.loads(contents)
    return contents, parse_evals(data)


def approval_inputs(config):
    """Hash approved datasets and in-project fixtures only on explicit enable."""
    from scripts.approved_binary import describe
    from scripts.inputs import input_specs
    root = config['root'].resolve()
    automatic = config.get('selection') == 'all'
    result = {}
    for name, settings in config['skills'].items():
        approved = {'datasets': {}, 'fixtures': []}
        if all(key in settings for key in ('train', 'holdout')):
            source = skill_source(config, settings)
            datasets = {split: local_path(root, settings[split]) for split in ('train', 'holdout')}
            if automatic and not all(path.exists() for path in datasets.values()):
                continue
            for split, path in datasets.items():
                raw, rows = dataset_snapshot(path)
                approved['datasets'][split] = {
                    'path': path.relative_to(root).as_posix(), 'sha256': sha256(raw).hexdigest(),
                }
                for row in rows:
                    _reject_out_of_project_fixtures(row.get('files', []), source, root)
                    for fixture in input_specs(row.get('files', []), source):
                        fixture_path = Path(fixture['source']).resolve(strict=True)
                        approved['fixtures'].append({
                            'split': split, 'case_id': row['id'], 'destination': fixture['destination'],
                            'path': fixture_path.relative_to(root).as_posix(), 'sha256': digest(fixture_path),
                        })
        approved['fixtures'].sort(key=lambda x: (x['split'], x['case_id'], x['destination'], x['path']))
        codex = settings.get('harnesses', {}).get('codex', {})
        if 'binary' in codex:
            approved['binary'] = describe(codex['binary'])
        if approved['datasets'] or 'binary' in approved:
            if automatic:
                approved['source'] = settings['source']
                if 'linked_target' in settings:
                    approved['linked_target'] = settings['linked_target']
            result[name] = approved
    return result


def _reject_out_of_project_fixtures(items, base, root):
    for item in items:
        raw = item.get('source') if isinstance(item, dict) else item
        if not isinstance(raw, str) or not raw:
            continue
        path = Path(raw)
        resolved = (path if path.is_absolute() else base / path).resolve()
        if not resolved.is_relative_to(root.resolve()):
            raise ValueError(f'Fixture source must be inside the approved project: {resolved}')


def approval_record(config, *, previous=None):
    from scripts.learning_linked_publication import source_grant

    record = {'config_sha256': config['fingerprint'], 'validation': approval_inputs(config),
              'editable_defaults': EDITABLE_DEFAULTS_APPROVAL_VERSION}
    grants = {name: grant for name, settings in config['skills'].items() if (grant := source_grant(settings))}
    if grants:
        record['linked_publication'] = grants
    bind_project(config['root'], config['state'], config.get('_project_identity'))
    if config.get('automation') is not None:
        from scripts.learning_automation import automation_approval
        record['automation'] = automation_approval(config)
        if config['automation'].get('followup_comparisons') is True:
            # A fresh approval of the same policy starts a new prospective window.
            record['followup_grant'] = secrets.token_hex(16)
        if config['automation'].get('reflect') is True:
            with connection(config) as db:
                db.execute('INSERT OR IGNORE INTO activity_state(id) VALUES (1)')
                if previous and config['automation'].get('ab_before_apply') is True:
                    from scripts.learning_description import preserve_completed_descriptions

                    try:
                        old = matching_marker(previous, config['fingerprint'])
                    except UnicodeError:
                        old = None
                    preserve_completed_descriptions(config, db, old)
            record['activity_v1'] = True
            record['continuous_v1'] = True
    return record


def activity_checkpoint(db, harness, session, turn, *, message_added, turn_added, tool_calls_added,
                        check_threshold=True):
    """Persist one cheap local checkpoint when any independent counter reaches 10."""
    db.execute('INSERT OR IGNORE INTO activity_state(id) VALUES (1)')
    db.execute('UPDATE activity_state SET messages=messages+?, completed_turns=completed_turns+?, '
               'tool_calls=tool_calls+? WHERE id=1', (int(message_added), int(turn_added), tool_calls_added))
    if not check_threshold:
        return False
    state = db.execute('SELECT * FROM activity_state WHERE id=1').fetchone()
    current = {'messages': state['messages'], 'completed_turns': state['completed_turns'],
               'tool_calls': state['tool_calls']}
    previous = {'messages': state['checkpoint_messages'], 'completed_turns': state['checkpoint_turns'],
                'tool_calls': state['checkpoint_tools']}
    buckets = {name: count // ACTIVITY_INTERVAL for name, count in current.items()}
    previous_buckets = {name: count // ACTIVITY_INTERVAL for name, count in previous.items()}
    if not any(buckets[name] > previous_buckets[name] for name in buckets):
        return False
    witness = json.dumps(['activity-v1', harness, session, turn], ensure_ascii=False)
    inserted = db.execute('INSERT OR IGNORE INTO activity_checkpoints(witness,messages,completed_turns,tool_calls) '
                          'VALUES (?,?,?,?)', (witness, current['messages'], current['completed_turns'],
                                              current['tool_calls'])).rowcount != 0
    if inserted:
        db.execute('UPDATE activity_state SET checkpoint_messages=?,checkpoint_turns=?,checkpoint_tools=? '
                   'WHERE id=1', (current['messages'], current['completed_turns'], current['tool_calls']))
    return inserted


def activity_status(db):
    db.execute('INSERT OR IGNORE INTO activity_state(id) VALUES (1)')
    state = db.execute('SELECT messages,completed_turns,tool_calls FROM activity_state WHERE id=1').fetchone()
    rows = db.execute('SELECT id FROM activity_checkpoints ORDER BY id DESC LIMIT 20').fetchall()
    return {'counts': {'messages': state['messages'], 'completed_turns': state['completed_turns'],
                       'tool_calls': state['tool_calls']}, 'threshold': ACTIVITY_INTERVAL,
            'checkpoint_count': db.execute('SELECT COUNT(*) FROM activity_checkpoints').fetchone()[0],
            'checkpoint_ids': [row['id'] for row in reversed(rows)]}


def same_approved_source(settings, approval):
    return (settings['source'] == approval.get('source')
            and settings.get('linked_target') == approval.get('linked_target'))


def require_model_approval(config, *, name=None):
    approval = config.get('approval')
    if not isinstance(approval, dict):
        raise ValueError('Model learning requires re-enable with approved train, holdout, and fixtures')
    automatic = config.get('selection') == 'all'
    skills = config['skills']
    if automatic and name is not None:
        if name not in skills:
            raise ValueError('Skill is no longer selected')
        skills = {name: skills[name]}
    for skill, settings in skills.items():
        stored = approval.get(skill)
        needs_datasets = all(key in settings for key in ('train', 'holdout'))
        needs_binary = 'binary' in settings.get('harnesses', {}).get('codex', {})
        if ((needs_datasets and (not isinstance(stored, dict)
                                 or set(stored.get('datasets', {})) != {'train', 'holdout'}))
                or (needs_binary and (not isinstance(stored, dict) or not stored.get('binary')))):
            raise ValueError('Model learning requires re-enable with approved train, holdout, and fixtures')
        if automatic and (needs_datasets or needs_binary) and not same_approved_source(settings, stored):
            raise ValueError('The selected skill source changed; re-enable learning')
    return approval


def approval_still_current(config, approval, *, name=None, recheck=None):
    """Check only identities the owner approved; never hash newly referenced fixtures."""
    from scripts.approved_binary import describe
    from scripts.inputs import input_specs
    root = config['root'].resolve()
    automatic = config.get('selection') == 'all'
    skills = config['skills']
    if automatic and name is not None:
        if name not in skills:
            return False
        skills = {name: skills[name]}
    for skill, settings in skills.items():
        codex = settings.get('harnesses', {}).get('codex', {})
        needs_binary = 'binary' in codex
        needs_datasets = all(key in settings for key in ('train', 'holdout'))
        if not needs_binary and not needs_datasets:
            continue
        expected = approval.get(skill)
        if not isinstance(expected, dict) or (automatic and not same_approved_source(settings, expected)):
            return False
        if needs_binary:
            if recheck is not None:
                recheck()
            try:
                if describe(codex['binary']) != expected.get('binary'):
                    return False
            except (OSError, TypeError, ValueError):
                return False
        if not all(key in settings for key in ('train', 'holdout')):
            continue
        source = skill_source(config, settings)
        fixtures = {(item['split'], item['case_id'], item['destination']): item
                    for item in expected.get('fixtures', [])}
        seen = set()
        for split in ('train', 'holdout'):
            if recheck is not None:
                recheck()
            path = local_path(root, settings[split])
            dataset = expected.get('datasets', {}).get(split, {})
            raw, cases = dataset_snapshot(path)
            if (dataset.get('path') != path.relative_to(root).as_posix()
                    or sha256(raw).hexdigest() != dataset.get('sha256')):
                return False
            for row in cases:
                try:
                    _reject_out_of_project_fixtures(row.get('files', []), source, root)
                except ValueError:
                    return False
                for spec in input_specs(row.get('files', []), source):
                    fixture_path = Path(spec['source']).resolve(strict=True)
                    key = (split, row['id'], spec['destination'])
                    seen.add(key)
                    approved_fixture = fixtures.get(key)
                    if not fixture_path.is_relative_to(root):
                        return False
                    relative = fixture_path.relative_to(root).as_posix()
                    if not approved_fixture or approved_fixture.get('path') != relative:
                        return False
                    if recheck is not None:
                        recheck()
                    if digest(fixture_path) != approved_fixture.get('sha256'):
                        return False
        if seen != set(fixtures):
            return False
    return True


def require_worker_enrollment(config, *, route_grants=None):
    """Only automatic workers need this gate. Capture and recovery have their own rules."""
    from scripts.learning_scheduler import launch_approved, worker_policy
    from scripts.learning_scheduler_registry import InspectionStopped

    if route_grants is None:
        if not launch_approved(config, scheduled=False):
            raise InspectionStopped
        return
    # The route and the scheduler check the same destination at this boundary.
    # Always reload it at the next check, including after opening the journal.
    destination = worker_policy(config, scheduled=False)
    if destination is None:
        raise InspectionStopped
    try:
        route_grants(destination=destination)
    except (OSError, ValueError) as error:
        raise InspectionStopped from error


@contextmanager
def connection(config, *, worker=False, route_grants=None, timeout=10):
    guarded = worker or route_grants is not None

    def check():
        if config.get('_project_identity'):
            from scripts.learning_promotion import directory_identity

            if directory_identity(config['root']) != config['_project_identity']:
                raise ProjectChanged
        if guarded:
            require_worker_enrollment(config, route_grants=route_grants)

    check()
    state = config['state']
    if config.get('managed_defaults') and config.get('hermes') and not (state / 'journal.sqlite').exists():
        # A confirmed shared policy can predate the first profile journal.
        bind_project(config['root'], state, config['_project_identity'])
    if config.get('task_profile') and (worker or '_profile_directories' in config):
        from scripts.learning_profile import profile_database

        database = profile_database(config, initialize=not worker)
    else:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        # The Home handoff attaches the existing project journal in mode=rw.
        database = closing(sqlite3.connect(state / 'journal.sqlite', timeout=timeout, uri=True))
    with database as db:
        # Opening SQLite can wait behind a change in owner or profile policy.
        check()
        db.row_factory = sqlite3.Row
        # executescript would commit a transaction opened by a previous
        # call. Start inside one script so a worker can undo all setup if
        # approval changed while SQLite waited for another writer.
        schema = SCHEMA
        if config.get('automation') is not None:
            from scripts.learning_observations import SCHEMA as OBSERVATIONS
            schema += OBSERVATIONS
        periodic = (config.get('automation') or {}).get('periodic_review') is not None and not config.get('hermes')
        # A periodic seed always writes. Reserve its writer up front rather
        # than upgrading a read transaction in competition with capture.
        begin = 'BEGIN IMMEDIATE;\n' if periodic else 'BEGIN;\n'
        db.executescript((begin if guarded else '') + schema)
        if periodic:
            from scripts.learning_periodic_schedule import ensure_schema
            check()
            ensure_schema(db)
        if config.get('hermes'):
            check()
            db.execute("""CREATE TABLE IF NOT EXISTS hermes_replies (
                session TEXT NOT NULL, turn TEXT NOT NULL, uid TEXT NOT NULL,
                PRIMARY KEY (session, turn), UNIQUE (session, uid))""")
            db.execute("""CREATE TABLE IF NOT EXISTS hermes_recovered_feedback (
                session TEXT NOT NULL, turn TEXT NOT NULL, target TEXT NOT NULL,
                final_uid TEXT NOT NULL, PRIMARY KEY (session, turn), UNIQUE (session, final_uid))""")
            db.execute("""CREATE TABLE IF NOT EXISTS hermes_skill_views (
                session TEXT NOT NULL, call_hash TEXT NOT NULL, receipt TEXT,
                PRIMARY KEY (session, call_hash))""")
        # The schedule seed can also open a transaction on manual paths.
        # Closing the connection on denial rolls back uncommitted changes.
        check()
        db.commit()
        if config.get('automation') is not None:
            from scripts.learning_journal_schema import ensure

            check()
            ensure(db, config, check=check)
        from scripts.learning_timing_store import recording

        check()
        with db, recording(db, config, check=check):
            check()
            yield db
            if not guarded:
                check()


def queue(db, witness):
    return db.execute('INSERT OR IGNORE INTO checkpoints(witness) VALUES (?)', (witness,)).rowcount != 0


def learning_view(config):
    """Build a read-only, metadata-only explanation of evidence and revision state."""
    from scripts.learning_worker import complete_harness_settings, unique_batch

    groups = {}
    current = {}
    for name, settings in config['skills'].items():
        try:
            source = skill_source(config, settings)
            current[name] = tree_hash(source)
        except (OSError, KeyError, TypeError, ValueError, RuntimeError):
            current[name] = None
    with connection(config) as db:
        evidence = db.execute('SELECT skill,version,independent,case_id,kind,reproducible,consumed '
                              'FROM evidence ORDER BY id').fetchall()
        for row in evidence:
            key = (row['skill'], row['version'], row['independent'], row['case_id'])
            group = groups.setdefault(key, {'skill': row['skill'], 'version': row['version'],
                                              'independent_case': row['independent'],
                                              'case_id': row['case_id'], 'evidence_count': 0,
                                              'verdicts': {}, 'reproducible': 0, 'consumed': 0})
            group['evidence_count'] += 1
            group['verdicts'][row['kind']] = group['verdicts'].get(row['kind'], 0) + 1
            group['reproducible'] += bool(row['reproducible'])
            group['consumed'] += bool(row['consumed'])
        rows_by_skill = {}
        for group in groups.values():
            rows_by_skill.setdefault((group['skill'], group['version']), []).append(group)

        preview = []
        policy = config.get('automation') or {}
        pending = [row['witness'] for row in db.execute("SELECT witness FROM checkpoints WHERE status != 'done'")]
        for name, settings in config['skills'].items():
            version = current[name]
            if version is None:
                preview.append({'skill': name, 'version': None, 'state': 'blocked',
                                'reason': 'Skill source is unavailable or changed',
                                'next_action': 'check_skill_source'})
                continue
            selected = db.execute('SELECT * FROM evidence WHERE skill=? AND version=? AND consumed=0 ORDER BY id',
                                  (name, version)).fetchall()
            if policy.get('reflect') and policy.get('ab_before_apply') is False:
                allowed = scheduled_source_allowed(config, name, settings)
                improve = policy.get('improve') is True and allowed
                reason = 'Eligible lessons use scheduled reflection' if improve else 'Automatic improvement is disabled'
                if not allowed:
                    reason = 'Linked source approved for observation only'
                preview.append({'skill': name, 'version': version, 'state': 'scheduled' if improve else 'capture_only',
                                'reason': reason,
                                'next_action': 'review_learning_status',
                                'evidence_count': len(selected),
                                'independent_cases': len({row['independent'] for row in selected}),
                                'groups': rows_by_skill.get((name, version), [])})
                continue
            reason = None
            if not all(key in settings for key in ('train', 'holdout')):
                reason = 'Capture only until train and holdout data are configured'
            elif not complete_harness_settings(settings):
                reason = 'Required harness model settings are incomplete'
            else:
                try:
                    approval = require_model_approval(config, name=name)
                    current_approval = approval_still_current(config, approval, name=name)
                except (OSError, KeyError, TypeError, ValueError, RuntimeError):
                    reason = 'Model learning settings or their required approval are unavailable'
                else:
                    if not current_approval:
                        reason = 'Approved datasets, fixtures, or harness settings changed; re-enable learning'
            if reason is not None:
                state, action = 'blocked', 'review_learning_configuration'
            elif not unique_batch(selected):
                state, action = 'insufficient_evidence', 'collect_independent_evidence'
                reason = 'Need one reproducible defect for this skill version'
            elif any(not witness.startswith('validation-retry:')
                     or witness.split(':', 2)[1] == name for witness in pending):
                state, action = 'queued', 'wait_for_worker'
                reason = 'A checkpoint is pending; the worker will validate eligible evidence'
            else:
                state, action = 'waiting_for_checkpoint', 'wait_for_checkpoint'
                reason = 'Evidence meets the minimum batch rule; the next checkpoint can review it'
            preview.append({'skill': name, 'version': version, 'state': state, 'reason': reason,
                            'next_action': action,
                            'evidence_count': len(selected),
                            'independent_cases': len({row['independent'] for row in selected}),
                            'groups': rows_by_skill.get((name, version), [])})

        history = []
        for row in db.execute('SELECT id,skill,version,status,path FROM revisions ORDER BY id DESC LIMIT 20'):
            item = {'id': row['id'], 'skill': row['skill'], 'version': row['version'], 'status': row['status']}
            report_path = Path(row['path']) / 'report.json'
            try:
                inside = report_path.resolve().is_relative_to((config['state'] / 'revisions').resolve())
                report = read_json(report_path) if inside and not report_path.is_symlink() else {}
            except (OSError, TypeError, ValueError):
                report = {}
            if not isinstance(report, dict):
                report = {}
            reason = revision_reason(report.get('reason'))
            if reason:
                item['reason'] = reason
            if isinstance(report.get('evidence'), list):
                item['evidence_count'] = len(report['evidence'])
            optimizer = report.get('optimizer')
            if isinstance(optimizer, dict) and optimizer.get('reused_from'):
                item['retry'] = 'reused_verified_proposal'
            elif report.get('status') == 'retry_suppressed':
                item['retry'] = 'suppressed'
            validations = report.get('validations', {})
            if isinstance(validations, dict) and validations:
                item['validation'] = {harness: {
                    'improved': len(data.get('improved', [])), 'regressed': len(data.get('regressed', []))}
                    for harness, data in validations.items()
                    if harness in ('codex', 'opencode', 'hermes') and isinstance(data, dict)
                    and isinstance(data.get('improved', []), list) and isinstance(data.get('regressed', []), list)}
            history.append(item)
    return {'groups': list(groups.values()), 'preview': preview, 'history': history}


def queue_message_checkpoint(db, *, at_boundary=False):
    count = db.execute('SELECT COUNT(*) FROM messages').fetchone()[0]
    boundary = count // MESSAGE_INTERVAL * MESSAGE_INTERVAL
    return bool(boundary and (not at_boundary or count == boundary) and queue(db, f'messages:{boundary}'))


def private_worker_file(path):
    descriptor = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY |
                         getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0), 0o600)
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        os.close(descriptor)
        raise ValueError('Learning worker needs a private regular file')
    return os.fdopen(descriptor, 'ab')


@contextmanager
def launch_files(config, *, scheduled, timer=False, wait=False, inherited_timer=None):
    """Keep the lock and log open through handoff, or yield None to defer."""
    import fcntl
    from scripts.learning_scheduler import launch_approved

    state = config['state']
    profile = config.get('task_profile') is not None
    lock_path = state / ('timer.lock' if timer else 'worker.lock')
    log_path = state / 'worker.log'
    if inherited_timer is not None and not timer:
        raise ValueError('Only an idle timer can transfer its lock')

    def current(*files):
        if not launch_approved(config, scheduled=scheduled):
            return False
        if not profile:
            return True
        try:
            return all(os.path.samestat(path.lstat(), os.fstat(stream.fileno())) for path, stream in files)
        except OSError:
            return False

    if profile and not current():
        yield None
        return
    with (nullcontext(inherited_timer) if inherited_timer is not None else private_worker_file(lock_path)) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not wait:
                yield None
                return
            fcntl.flock(lock, fcntl.LOCK_EX)
        if profile and not current((lock_path, lock)):
            yield None
            return
        with private_worker_file(log_path) as log:
            if not current((lock_path, lock), (log_path, log)):
                yield None
                return
            yield lock, log


def profile_arguments(config):
    """Carry the selected directories and file across exec, outside the registry."""
    if not (profile := config.get('task_profile')):
        return []
    from scripts.learning_profile import profile_origin
    args = ['--hermes-home', str(profile)]
    if '_profile_directories' in config:
        args.extend(('--hermes-origin', profile_origin(config)))
    if journal := config.get('_profile_journal'):
        args.extend(('--hermes-journal', str(journal[0]), str(journal[1])))
    return args


def wake(config, *, home_lesson_origin=None, home_lesson_witness=None, scheduler=False, home_delivery=False):
    from scripts.learning_automation import permits
    if config.get('automation_needs_approval') or not permits(config, 'background'):
        return
    # Hand the lock to the child before returning, so repeated delivery while a
    # worker is active cannot create a backlog of redundant processes.
    isolation = ['-I', '-S'] if sys.flags.isolated and sys.flags.no_site else []
    command = [sys.executable, *isolation, '-B', str(Path(__file__).resolve())]
    command.extend(profile_arguments(config))
    args = ['work', str(config['root'])]
    if config.get('task_profile') is not None:
        from scripts.learning_profile import worker_purpose
        args.extend(('--hermes-wake', worker_purpose(config)))
    if scheduler:
        args.append('--scheduler')
    if home_delivery:
        args.append('--home-delivery')
    if home_lesson_origin is not None:
        args.extend(('--home-lesson-origin', str(home_lesson_origin)))
        if home_lesson_witness is not None:
            args.extend(('--home-lesson-witness', home_lesson_witness))
    # Only a routed wake must wait. The active Home worker cannot discover
    # the origin or witness, and the sender has already released its own lock.
    with launch_files(config, scheduled=scheduler, wait=home_lesson_origin is not None) as files:
        if files is None:
            return
        lock, log = files
        if home_lesson_origin is not None:
            from scripts.learning_home import task_launch_approved
            if not task_launch_approved(config, home_lesson_origin):
                return
        return subprocess.Popen(
            [*command, *args, '--lock-fd', str(lock.fileno())],
            cwd=config['root'], stdin=subprocess.DEVNULL, stdout=log,
            stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(lock.fileno(),),
        )


def binding(config, loaded):
    if not loaded:
        return {}
    from scripts.learning_journal import _path

    entries = {}
    for entry in loaded:
        if path := _path(entry):
            entries.setdefault(path, []).append(entry)
    bindings = {}
    for name, opts in config['skills'].items():
        try:
            source = skill_source(config, opts)
            markdown = source / 'SKILL.md'
            if receipts := entries.get(markdown):
                content = digest(markdown)
                if all(entry.get('hash') == content for entry in receipts):
                    version = tree_hash(source)
                    if all(entry.get('snapshot_hash') == version for entry in receipts):
                        bindings[name] = version
        except (OSError, ValueError):
            if config.get('selection') != 'all':
                raise
    return bindings


def source_inventory(config, *, hermes=False):
    from scripts.learning_home import home_configuration

    versions = _scope_inventory(config, hermes=hermes)
    home = home_configuration(config)
    if home is not None:
        known = {version['path'] for version in versions}
        versions.extend(version for version in _scope_inventory(home, hermes=hermes)
                        if version['path'] not in known and not version.get('linked'))
    return versions


def _scope_inventory(config, *, hermes):
    versions = []
    if 'sessions' not in config['sources']:
        return versions
    settings_by_name = {**config['skills'], **config.get('excluded_sources', {})}
    for settings in settings_by_name.values():
        try:
            source = skill_source(config, settings)
            markdown = source / 'SKILL.md'
            content = markdown.read_bytes()
            version = {'path': str(markdown), 'hash': sha256(content).hexdigest(),
                       'snapshot_hash': tree_hash(source)}
            if 'linked_target' in settings:
                version['linked'] = True
            if hermes:
                # Hermes decodes SKILL.md with utf-8-sig and universal newlines.
                decoded = content.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')
                version['content_hash'] = sha256(decoded.encode()).hexdigest()
            versions.append(version)
        except (OSError, ValueError):
            # A source being edited can still be observed as an unbound turn.
            continue
    return versions


def _excluded_binding(config, home, loaded):
    if binding({**config, 'skills': config.get('excluded_sources', {})}, loaded):
        return True
    if home is None:
        return False
    excluded = set(config.get('excluded_skills', ())) | set(home.get('excluded_skills', ()))
    sources = {**home['skills'], **home.get('excluded_sources', {})}
    relevant = {name: item for name, item in sources.items() if name in excluded}
    return bool(binding({**home, 'skills': relevant}, loaded))


def selected_version(config, name, versions):
    if name in versions:
        return versions[name]
    settings = config['skills'].get(name)
    version = None
    if settings:
        try:
            source = skill_source(config, settings)
            version = tree_hash(source)
        except (OSError, ValueError):
            if config.get('selection') != 'all':
                raise
    versions[name] = version
    return version


def record(db, witness, skill, version, origin, harness, session, turn, independent, case_id, kind, note,
           reproducible=False):
    return db.execute(
        'INSERT OR IGNORE INTO evidence(witness,skill,version,origin,harness,session,turn,'
        'independent,case_id,kind,note,reproducible) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
        (witness, skill, version, origin, harness, session, turn, independent, case_id, kind,
         sanitize(note), int(reproducible)),
    ).rowcount != 0



def record_feedback(db, harness, session, turn, target_turn, text, *, kind=None):
    kind = kind or classify(text)
    if kind:
        prior = db.execute(
            'SELECT turn,bindings,excerpt FROM messages WHERE harness=? AND session=? AND role=\'assistant\' '
            'AND turn=?',
            (harness, session, target_turn),
        ).fetchone()
        associated = json.loads(prior['bindings']) if prior else {}
        if len(associated) > 1:
            named = {name: version for name, version in associated.items()
                     if re.search(r'(?<![\w-])' + re.escape(name) + r'(?![\w-])', text, re.I)}
            if len(named) == 1:
                associated = named
        if len(associated) == 1:
            name, version = next(iter(associated.items()))
            tagged = CASE_TAG.search(text)
            case_id = tagged.group(1) if tagged else None
            # A conversation cannot assert that a correction is reproducible.
            # Durably graded evidence for the same case must already exist.
            prior_case = db.execute(
                'SELECT independent,kind,reproducible FROM evidence WHERE skill=? AND version=? AND case_id=? '
                'ORDER BY (kind=\'failure\' AND reproducible=1) DESC, id LIMIT 1', (name, version, case_id),
            ).fetchone()
            reproducible = kind == 'correction' and prior_case and (
                prior_case['kind'] == 'failure' and prior_case['reproducible'])
            prompt = db.execute(
                'SELECT case_key FROM messages WHERE harness=? AND session=? AND turn=? AND role=\'user\'',
                (harness, session, prior['turn']),
            ).fetchone()
            family = f'session:{harness}:{session}'
            if prompt and prompt['case_key']:
                family = f'prompt:{prompt["case_key"]}'
            witness = json.dumps([harness, session, turn, prior['turn'], name, kind])
            note = text
            if kind == 'success' and prior['excerpt']:
                note = f'{text}\nConfirmed prior answer: {prior["excerpt"]}'
            return record(db, witness, name, version, 'session', harness, session, prior['turn'],
                          prior_case['independent'] if prior_case else family,
                          case_id, kind, note, bool(reproducible))
    return False


def add_model_steps(db, harness, session, turn, steps, *, schedule):
    inserted = db.execute(
        'INSERT OR IGNORE INTO model_steps VALUES (?,?,?,?)', (harness, session, turn, steps),
    ).rowcount
    if inserted and schedule:
        total = db.execute('SELECT SUM(steps) FROM model_steps').fetchone()[0]
        if total // MODEL_STEP_INTERVAL > (total - steps) // MODEL_STEP_INTERVAL:
            return queue(db, f'model-steps:{total // MODEL_STEP_INTERVAL * MODEL_STEP_INTERVAL}')
    return False


def retain_task_content(automation):
    from scripts.learning_automation import capture_tasks
    return capture_tasks(automation)


def observe(project, harness, session, turn, role, text, loaded, *, target_turn=None,
            diagnostic=None, hermes_home=None, hermes_uid=None,
            model_steps=0, defer_feedback=False, tool_events=None, capture_facts=None, artifact_snapshot=True,
            scope_root=None, arm_on_completion=False, receipt=None):
    from scripts import learning_journal as journal

    if receipt is not None:
        receipt.update(status='rejected', reason='capture_disabled')
    explicit_target = None if journal.adjacent_only(capture_facts) else target_turn
    recover_on_completion = (role == 'assistant' and hermes_home is None and harness in {'codex', 'opencode'}
                             and (scope_root is None or str(Path(project).resolve()) == scope_root))
    try:
        config = config_for(project, hermes_home=hermes_home)
    except (OSError, ValueError):
        if recover_on_completion:
            from scripts.learning_experience_publish import wake_recovery

            wake_recovery(project)
        raise
    if recover_on_completion and (not config or config.get('automation_needs_approval')):
        from scripts.learning_experience_publish import wake_recovery

        wake_recovery(project)
    if (not config or 'sessions' not in config['sources']
            or scope_root is not None and str(config['root']) != scope_root):
        return False
    allowed = {'hermes'} if hermes_home is not None else {'codex', 'opencode'}
    if harness not in allowed or role not in {'user', 'assistant', 'abandoned'}:
        raise ValueError('Invalid message origin')
    if not all(isinstance(x, str) and x for x in (session, turn)) or not isinstance(text, str):
        raise ValueError('Messages need durable session and turn identities')
    if type(model_steps) is not int or not 0 <= model_steps <= 2**31 - 1 or (model_steps and role != 'assistant'):
        raise ValueError('Invalid completed model step count')
    if type(artifact_snapshot) is not bool:
        raise ValueError('artifact_snapshot must be a boolean')
    if harness == 'codex' and role == 'user':
        from scripts.codex_history import is_suggestion_request

        if is_suggestion_request(text):
            return False
    from scripts.learning_observations import expire_task_prompts, finish_task_prompt, save_task_text


    from scripts.learning_observations import (observation_kind, retained_text, save_artifact_snapshot,
                                               save_completed_turn, save_feedback)

    automation = config.get('automation')
    auto = automation is not None
    retain_task_text = retain_task_content(automation)
    activity_enabled = (config.get('activity_v1') is True and auto
                        and (config.get('automation') or {}).get('reflect') is True and hermes_home is None)
    hermes_activity_enabled = (config.get('activity_v1') is True and auto
                               and (config.get('automation') or {}).get('reflect') is True
                               and config.get('auto_import') is True and hermes_home is not None)
    from scripts import learning_home

    final = role in ('assistant', 'abandoned')
    home = learning_home.home_configuration(config) if final else None
    if final and (_excluded_binding(config, home, loaded)
                  or journal.excluded(config, home, loaded, capture_facts)):
        if receipt is not None:
            receipt.update(reason='excluded')
        with connection(config) as db:
            # Native adapters capture the prompt at turn start. Discard its pending
            # material before it can become evaluation or reflection evidence.
            key = (harness, session, turn)
            if not db.in_transaction:
                db.execute('BEGIN IMMEDIATE')
            final_exists = db.execute("SELECT 1 FROM messages WHERE harness=? AND session=? AND turn=? AND role='assistant'",
                                      key).fetchone()
            if not final_exists:
                from scripts.learning_scheduler import preserve_live_activity

                journal.opencode_exclusion(db, config, key, receipt, remember=True)
                finish_task_prompt(db, *key)
                with preserve_live_activity(db):
                    had_prompt = db.execute(
                        "DELETE FROM messages WHERE harness=? AND session=? AND turn=? AND role='user'", key
                    ).rowcount
                db.execute('DELETE FROM pending_feedback WHERE harness=? AND session=? AND turn=?', key)
                # Capture-only journals may predate automation or retain its
                # tables from an earlier enrollment. Never install them here.
                from scripts.learning_observations import clear_artifact_inspection, close_artifact_turn

                tables = {r[0] for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                    "('artifact_turn_snapshots','task_checks','artifact_inspection_windows')")}
                had_snapshot = 'artifact_turn_snapshots' in tables and db.execute(
                    'DELETE FROM artifact_turn_snapshots WHERE harness=? AND session=? AND turn=?', key
                ).rowcount
                had_inspection = clear_artifact_inspection(db, *key, tables=tables)
                # With capture only, a busy ledger can be the sole remaining
                # record on replay. Closing it never creates a new ledger.
                if not auto or had_prompt or had_snapshot or had_inspection:
                    close_artifact_turn(config, *key)
        return False
    if role == 'abandoned':
        from scripts.learning_observations import clear_artifact_inspection, close_artifact_turn, normalize_events

        cancelled = False
        if (config['state'] / 'journal.sqlite').exists():
            with connection(config) as db:
                if journal.opencode_exclusion(db, config, (harness, session, turn), receipt):
                    return False
                if auto:
                    clear_artifact_inspection(db, harness, session, turn)
                roles = {r[0] for r in db.execute('SELECT role FROM messages WHERE harness=? AND session=? AND turn=?',
                                                  (harness, session, turn))}
                if 'user' in roles and 'assistant' not in roles:
                    cancelled = True
                    db.execute('DELETE FROM pending_feedback WHERE harness=? AND session=? AND turn=?',
                               (harness, session, turn))
                    finish_task_prompt(db, harness, session, turn)
                    journal.record(db, config, (harness, session, turn), state='abandoned', facts=capture_facts,
                                   loaded=loaded, normalized=normalize_events(harness, tool_events)
                                   if isinstance(tool_events, list) else None)
        if not close_artifact_turn(config, harness, session, turn):
            raise OSError('Could not close the cancelled artifact window')
        if receipt is not None:
            receipt.clear()
            if cancelled:
                receipt.update(status='abandoned')
            else:
                receipt.update(status='rejected', reason='no_pending_prompt')
        return False
    labels = binding(config, loaded)
    if labels and journal.reads(capture_facts):
        labels = journal.consistent_bindings(config, labels, capture_facts)
    case_key = prompt_key(text) if role == 'user' else None
    excerpt = retained_text(text) if auto else (sanitize(text)[:500] if role == 'assistant' and labels else None)
    after_turn_pending = False
    periodic_pending = False
    paired = False
    capture = config
    observed = None
    if hermes_home is not None and arm_on_completion and role == 'assistant':
        from scripts.learning_profile import profile_context
        from scripts.learning_scheduler import timer_target

        scope = profile_context(config['root'], hermes_home)
        if not scope:
            return False
        capture = {**config, **scope}
        observed = timer_target(capture)
    rollout = None
    if harness == 'codex' and role == 'user' and scope_root and journal.enabled(config):
        from scripts import learning_codex_terminal

        rollout = learning_codex_terminal.reference(config, session, turn, journal._metadata(capture_facts))
    with connection(capture) as db:
        if journal.opencode_exclusion(db, config, (harness, session, turn), receipt):
            return False
        uid = sha256(hermes_uid.encode()).hexdigest() if hermes_home and isinstance(hermes_uid, str) and hermes_uid else None
        if rollout or (harness == 'codex' and role == 'user' and target_turn):
            # Wait out rollback-journal readers before confirming rollout consent.
            db.execute('BEGIN EXCLUSIVE' if rollout else 'BEGIN IMMEDIATE')
            if rollout and not learning_codex_terminal.approved(config, rollout):
                return False
        if harness == 'codex' and role == 'user' and target_turn:
            # A recovered answer may have superseded the hook's last assistant pointer.
            latest = db.execute("SELECT turn,role FROM messages WHERE harness='codex' AND session=? "
                                "ORDER BY seq DESC LIMIT 1", (session,)).fetchone()
            if latest and (latest['role'] != 'assistant' or latest['turn'] != target_turn):
                target_turn = None
        if uid and role == 'user':
            db.execute('BEGIN IMMEDIATE')
            latest = db.execute(
                "SELECT turn,role FROM messages WHERE harness='hermes' AND session=? ORDER BY seq DESC LIMIT 1",
                (session,),
            ).fetchone()
            prior = db.execute('SELECT turn FROM hermes_replies WHERE session=? AND uid=?',
                               (session, uid)).fetchone()
            target_turn = (prior['turn'] if latest and prior and latest['role'] == 'assistant'
                           and latest['turn'] == prior['turn'] else None)
        activity = nullcontext()
        if role == 'assistant':
            if not db.in_transaction:
                db.execute('BEGIN IMMEDIATE')
            if journal.cancelled(db, (harness, session, turn)):
                if receipt is not None:
                    receipt.update(status='abandoned', reason='already_abandoned')
                return False
            user = db.execute("SELECT excerpt FROM messages WHERE harness=? AND session=? AND turn=? AND role='user'",
                              (harness, session, turn)).fetchone()
            if hermes_home is not None and user is None:
                # Preserve the incomplete observation without treating a lone
                # profile reply as a confirmed live completion in either scope.
                from scripts.learning_scheduler import preserve_live_activity

                activity = preserve_live_activity(db)
        with activity:
            message = db.execute(
                'INSERT OR IGNORE INTO messages(harness,session,turn,role,bindings,diagnostic,case_key,excerpt) '
                'VALUES (?,?,?,?,?,?,?,?)',
                (harness, session, turn, role, json.dumps(labels), sanitize(diagnostic) if diagnostic else None,
                 case_key, excerpt),
            )
        inserted = message.rowcount
        sample = auto and config['automation'].get('followup_comparisons') is True
        if inserted and role == 'user' and hermes_home is not None and sample:
            from scripts.learning_followup_samples import capture as followup_capture
            followup_capture(db, config, (harness, session, turn), message.lastrowid, role, capture_facts, hermes_home)
        if inserted and auto and labels and role == 'assistant' and hermes_home is None:
            from scripts.history_sources import record_binding_profile

            record_binding_profile(db, message.lastrowid, harness)
        request_open = False
        if inserted and role == 'user' and auto:
            from scripts.learning_timing_store import begin

            request_open = begin(db, message.lastrowid, journal._metadata(capture_facts).get('timing'))
            if request_open and rollout:
                learning_codex_terminal.remember(db, message.lastrowid, rollout)
            # Legacy feedback remains adjacent. A durable, same-session link
            # can independently revise a journal result after a later turn.
            if target_turn or (harness == 'codex' and explicit_target):
                journal.pending_link(db, config, (harness, session, turn), message.lastrowid,
                                     target_turn or explicit_target, classify(text))
            expire_task_prompts(db, harness, session)
            if retain_task_text:
                from scripts.learning_dialogue import record_target

                dialogue_turn = target_turn
                if harness == 'codex' and not dialogue_turn:
                    from scripts.learning_codex_continuity import previous

                    # The prior answer was delivered in a different native turn.
                    # Only task planning can revalidate it as dialogue context.
                    dialogue_turn = previous(db, session, turn)
                record_target(db, harness, session, turn, dialogue_turn)
        if inserted and uid and role == 'assistant' and (labels or auto):
            db.execute('INSERT OR IGNORE INTO hermes_replies(session,turn,uid) VALUES (?,?,?)',
                       (session, turn, uid))
        if inserted and role == 'user' and defer_feedback:
            db.execute('DELETE FROM pending_feedback WHERE harness=? AND session=?', (harness, session))
        if inserted and role == 'user' and auto and artifact_snapshot:
            save_artifact_snapshot(db, config, harness, session, turn, text)
        if inserted and role == 'user' and target_turn and observation_kind(text, config):
            if defer_feedback or auto:
                db.execute('INSERT INTO pending_feedback VALUES (?,?,?,?,?)',
                           (harness, session, turn, target_turn, sanitize(text)))
            else:
                record_feedback(db, harness, session, turn, target_turn, text)
        elif inserted and role == 'user' and retain_task_text and not observation_kind(text, config):
            save_task_text(db, message.lastrowid, role, text, excerpt, pending=True)
        if not inserted and role == 'assistant' and auto:
            # A replay can release a window left open by a busy ledger. It cannot issue evidence.
            from scripts.learning_observations import close_artifact_turn

            close_artifact_turn(config, harness, session, turn)
            journal.duplicate(db, config, (harness, session, turn), text, loaded, labels, capture_facts, tool_events)
        if inserted and role == 'assistant':
            paired = user is not None
            if paired and hermes_home is not None and harness == 'hermes':
                _record_hermes_view_receipts(db, session, tool_events)
            experience_enabled = (auto and paired and hermes_home is None
                                  and config['automation'].get('reflect') is True)
            observation_start = (db.execute('SELECT COALESCE(MAX(id),0) FROM observations').fetchone()[0]
                                 if activity_enabled or hermes_activity_enabled or experience_enabled else 0)
            tool_calls_added = 0
            normalized = None
            joint = {} if len(labels) > 1 and journal.enabled(config) else None
            if auto:
                from scripts.learning_observations import normalize_events

                normalized = normalize_events(harness, tool_events)
                tool_calls_added = save_completed_turn(db, harness, session, turn, text, labels, tool_events,
                                                       config=config, capture_facts=capture_facts,
                                                       normalized=normalized, joint=joint) or 0
            if activity_enabled:
                activity_checkpoint(db, harness, session, turn, message_added=True,
                                    turn_added=paired, tool_calls_added=tool_calls_added)
            elif hermes_activity_enabled and paired:
                db.execute('INSERT OR IGNORE INTO hermes_activity_turns(session,turn,tool_calls) VALUES (?,?,?)',
                           (session, turn, tool_calls_added))
            if paired and config['scope'] == 'project' and loaded:
                learning_home.remember_read(db, config, home, harness, session, turn, loaded, labels,
                                            profile=hermes_home)
            feedback = db.execute(
                'DELETE FROM pending_feedback WHERE harness=? AND session=? AND turn=? RETURNING target,text',
                (harness, session, turn),
            ).fetchone()
            home_feedback = False
            if feedback:
                kind = observation_kind(feedback['text'], config)
                home_feedback = bool(paired and auto and kind and config['scope'] == 'project'
                                     and learning_home.record_feedback(db, config, harness, session, turn,
                                                                       feedback['target'], feedback['text'], kind))
                if not home_feedback:
                    record_feedback(db, harness, session, turn, feedback['target'], feedback['text'], kind=kind)
                    if auto and kind:
                        save_feedback(db, harness, session, turn, feedback['target'], feedback['text'], kind,
                                      reflect=config['automation'].get('reflect') is True)
            journal.record(db, config, (harness, session, turn), loaded=loaded, bindings=labels,
                           facts=capture_facts, normalized=normalized if isinstance(tool_events, list) else None,
                           feedback=not home_feedback, joint=joint)
            if paired and sample:
                from scripts.learning_followup_samples import capture as followup_capture
                followup_capture(db, config, (harness, session, turn), message.lastrowid, role, capture_facts, hermes_home)
            if paired:
                # A standalone teaching turn may have no previous turn to target.
                keep = (retain_task_text and not feedback and user['excerpt']
                        and not observation_kind(user['excerpt'], config))
                finish_task_prompt(db, harness, session, turn, keep=keep)
                if keep:
                    save_task_text(db, message.lastrowid, role, text, excerpt)
            if paired and (activity_enabled or hermes_activity_enabled) and not defer_feedback:
                if not feedback:
                    from scripts.learning_observations import save_standalone_rule
                    from scripts.learning_reflection import standalone_rule

                    home_rule = (config['scope'] == 'project' and user and user['excerpt']
                                 and standalone_rule(user['excerpt'])
                                 and learning_home.record_feedback(db, config, harness, session, turn, turn,
                                                                   user['excerpt'], 'correction'))
                    if not home_rule:
                        save_standalone_rule(db, harness, session, turn)
                if activity_enabled:
                    from scripts.learning_after_turn import enqueue_observations
                    fresh = db.execute("SELECT * FROM observations WHERE id>? AND harness=? AND session=? "
                                       "ORDER BY id", (observation_start, harness, session)).fetchall()
                    from scripts.learning_automation import options
                    from scripts import learning_activity

                    triggers = options(automation, 'after_turn')
                    queued = []
                    if triggers['enabled']:
                        eligible = [r for r in fresh if triggers['on_correction'] or r['kind'] != 'correction']
                        queued = enqueue_observations(db, eligible)
                        if not queued:
                            queued = learning_activity.enqueue(
                                db, config, harness, session, turn, fresh=fresh, prompt=user['excerpt'],
                                previous=target_turn, bindings=labels, feedback=kind if feedback else None)
                    if queued:
                        from scripts.learning_after_turn import budget_available
                        after_turn_pending = budget_available(db)
            if paired and hermes_activity_enabled and retain_task_text and config.get('scope') == 'project':
                from scripts import learning_activity

                fresh = db.execute("SELECT * FROM observations WHERE id>? AND harness=? AND session=? AND turn=? "
                                   "ORDER BY id", (observation_start, harness, session, turn)).fetchall()
                # Profile work can only review ordinary tasks. Explicit feedback
                # is handled in the jointly approved import path.
                if not feedback:
                    learning_activity.enqueue(db, config, harness, session, turn, fresh=fresh, prompt=user['excerpt'],
                                              previous=target_turn, bindings=labels, feedback=None)
            if experience_enabled:
                from scripts.learning_after_turn import budget_available
                from scripts import learning_experience

                learning_experience.enqueue(db, config, after_id=observation_start)
                if learning_experience.pending(db):
                    after_turn_pending |= budget_available(db)
            if model_steps and paired:
                add_model_steps(db, harness, session, turn, model_steps,
                                schedule=hermes_home is None and config.get('activity_v1') is None)
            periodic = (config.get('automation') or {}).get('periodic_review')
            if periodic is not None and hermes_home is None and paired:
                from scripts.learning_periodic_schedule import enqueue_completed_turn
                periodic_pending = enqueue_completed_turn(db, config, harness, session, turn)
        elif inserted and role == 'user' and activity_enabled:
            activity_checkpoint(db, harness, session, turn, message_added=True, turn_added=False,
                                tool_calls_added=0, check_threshold=False)
        if (inserted and hermes_home is None and config.get('activity_v1') is None
                and (role == 'assistant' or not defer_feedback)):
            queue_message_checkpoint(db, at_boundary=role == 'user')
        legacy_pending = hermes_home is None and db.execute(
            "SELECT 1 FROM checkpoints WHERE status != 'done' LIMIT 1").fetchone()
        pending = bool(legacy_pending) or after_turn_pending or periodic_pending
        if auto and inserted and role == 'assistant' and hermes_home is None and (paired or not activity_enabled):
            from scripts.learning_batch import due
            pending = bool(pending) or due(db, config['automation'], include_catchup=paired)
    if pending:
        wake(config)
    if (role == 'assistant' and config['scope'] == 'project' and hermes_home is None
            and config.get('learning_permissions', {}).get('background', True)
            and (paired or not inserted)):
        learning_home.dispatch(config)
    if arm_on_completion and inserted and role == 'assistant' and (hermes_home is None or paired):
        from scripts.learning_scheduler import ProfileCompletion, arm

        if hermes_home is None:
            arm(project, hermes_home)
        elif observed:
            arm(project, hermes_home, observed=ProfileCompletion(observed, message.lastrowid))
    if receipt is not None:
        receipt.clear()
        receipt.update(status='inserted' if inserted else 'duplicate')
        if harness == 'hermes' and role == 'user':
            receipt['request_open'] = request_open
        if harness == 'codex' and request_open:
            from scripts.learning_timing_store import codex_anchor

            if anchor := codex_anchor(journal._metadata(capture_facts)):
                receipt['request_anchor'] = anchor
    return bool(inserted)


def snapshot_hash(source):
    """The package projection used by copy_tree(skill=True) before A/B."""
    hash_value = sha256()
    for path in sorted(source.rglob('*')):
        rel = path.relative_to(source)
        if any(part in EXCLUDED for part in rel.parts) or rel.parts[0] in {'evals', 'tests'}:
            continue
        if path.is_symlink():
            raise ValueError(f'Symlink in skill: {rel}')
        if path.is_file() and not path.name.endswith('.pyc'):
            hash_value.update(rel.as_posix().encode() + b'\0' + path.read_bytes() + b'\0')
    return hash_value.hexdigest()


def eval_context(workspace, project=None, *, allow_unbound=False):
    config = config_for(project or workspace) or (config_for(Path.cwd()) if not project else None)
    if not config or 'evals' not in config['sources']:
        return None
    manifest = read_json(workspace / 'manifest.json')
    name = manifest.get('skill_id')
    if manifest.get('kind') != 'quality' or name not in config['skills'] or manifest.get('learning_internal'):
        return None
    if manifest.get('harness') not in HARNESSES:
        return None
    source = skill_source(config, config['skills'][name])
    version = tree_hash(source)
    candidate = snapshot_hash(source)
    if tree_hash(source) != version:
        return None
    variants = {arm for arm, entry in manifest['configurations'].items() if entry.get('snapshot_hash') == candidate}
    if not variants and not allow_unbound:
        return None
    return config, manifest, name, version, variants


def observed_runs(workspace, variants, *, include_pilot=False):
    phases = [workspace, workspace / 'pilot'] if include_pilot else [workspace]
    for phase in phases:
        for path in sorted(phase.glob('eval-*/*/run-*/run.json')):
            arm = path.parent.parent.name
            if arm in variants:
                run = read_json(path)
                if run.get('status') != 'completed' or not run.get('run_id'):
                    continue
                if bool(run.get('attached')) != (arm != 'without_skill'):
                    continue
                meta = read_json(path.parent / 'eval_metadata.json')
                yield path.parent, run, meta


def independence(meta):
    group = meta.get('group')
    return f'group:{group}' if group is not None else f'case:{meta["eval_id"]}'


def graded_checks(grade, *, judge=False):
    checks = grade.get('expectations', [])
    if grade.get('status') != 'completed' or not grade.get('evaluation_complete') or not checks:
        return None
    accepted_sources = {'deterministic', 'judge'} if judge else {'deterministic'}
    if not all(type(x.get('passed')) is bool and x.get('source') in accepted_sources for x in checks):
        return None
    return checks


def reproducible_failure(checks):
    return bool(checks and any(x['source'] == 'deterministic' and not x['passed'] for x in checks))


def evaluation_checkpoint(db, config, witness):
    if config.get('activity_v1') is True:
        from scripts.learning_batch import due

        return due(db, config['automation'])
    queue(db, witness)
    return True


def notify_eval(workspace, *, project=None):
    from scripts.grading_store import read_grading

    workspace = Path(workspace).resolve()
    context = eval_context(workspace, project)
    if not context:
        return False
    config, manifest, name, version, variants = context
    report = read_json(workspace / 'benchmark.json')
    if (report.get('errors') != 0 or report.get('validation_errors') or not manifest.get('controlled')
            or not manifest.get('environment_consistent')):
        return False
    added = pending = False
    with connection(config) as db:
        for path, run, meta in observed_runs(workspace, variants):
            if run.get('installed_hash') != meta.get('snapshot_hash'):
                continue
            grade, _, provenance = read_grading(path)
            checks = graded_checks(grade, judge=bool((provenance or manifest).get('judge_model')))
            if not checks:
                continue
            case_id = meta['eval_id']
            kind = 'success' if all(x['passed'] for x in checks) else 'failure'
            note = 'Independent evaluation: ' + '; '.join(
                f'{x["text"]}: {"pass" if x["passed"] else "fail"}' for x in checks)
            added |= record(db, f'ab:{run["run_id"]}:{name}', name, version, 'ab', manifest['harness'],
                            str(workspace), run['run_id'], independence(meta), case_id, kind, note,
                            reproducible_failure(checks))
        if added:
            last_id = db.execute('SELECT MAX(id) FROM evidence').fetchone()[0]
            pending = evaluation_checkpoint(db, config, f'ab:{workspace}:{last_id}')
    if pending:
        wake(config)
    return added


def notify_feedback(workspace, feedback_path, *, project=None, selection=None):
    """Import a review and report whether it contributed skill evidence."""
    return ingest_feedback(workspace, feedback_path, project=project, selection=selection)['new_evidence']


def ingest_feedback(workspace, feedback_path, *, project=None, selection=None):
    from scripts.generate_review import validate_feedback_entries
    from scripts.grading_store import load_selection, read_grading

    workspace = Path(workspace).resolve()
    result = {'new_evidence': False, 'new_baseline_feedback': False}
    context = eval_context(workspace, project, allow_unbound=True)
    if not context:
        return result
    config, manifest, name, version, variants = context
    feedback = read_json(feedback_path)
    if not isinstance(feedback, dict) or feedback.get('status') != 'complete' or feedback.get('schema_version') != 1:
        return result
    validate_feedback_entries(feedback)
    selected = load_selection(workspace, selection)
    runs = {}
    baseline = manifest['configurations'].get('without_skill')
    if baseline is not None and baseline.get('snapshot_hash') is None:
        variants.add('without_skill')
    for path, run, meta in observed_runs(workspace, variants, include_pilot=selected is None):
        is_baseline = path.parent.name == 'without_skill'
        if is_baseline and (meta.get('snapshot_hash') is not None
                            or meta.get('configuration', 'without_skill') != 'without_skill'
                            or run.get('installed_hash') is not None
                            or (run.get('environment') or {}).get('candidate') is not None):
            continue
        view_id = run['run_id']
        attempt = None
        if selected is not None:
            attempt = selected['runs'][path.relative_to(workspace).as_posix()]['selected']
        checks = None
        if not is_baseline or selected is not None:
            grade, _, provenance = read_grading(path, attempt)
            if not is_baseline:
                checks = graded_checks(grade, judge=bool((provenance or manifest).get('judge_model')))
            if selected is not None:
                view_id = f'{view_id}@{provenance["attempt_id"] if provenance else "legacy"}'
        runs[view_id] = (run, meta, checks, is_baseline)
    pending = False
    with connection(config) as db:
        for entry in feedback['reviews']:
            review_id = entry.get('run_id')
            match = runs.get(review_id)
            note = entry.get('feedback', '')
            if not entry.get('reviewed') or not match:
                continue
            run, meta, checks, is_baseline = match
            if entry.get('snapshot_hash') != meta.get('snapshot_hash') or run.get('installed_hash') != meta.get('snapshot_hash'):
                continue
            case_id = meta['eval_id']
            if is_baseline:
                if note.strip():
                    result['new_baseline_feedback'] |= db.execute(
                        'INSERT OR IGNORE INTO baseline_feedback(workspace,run_id,review_id,harness,skill,case_id,note) '
                        'VALUES (?,?,?,?,?,?,?)',
                        (str(workspace), run['run_id'], review_id, manifest['harness'], name, case_id, sanitize(note)),
                    ).rowcount != 0
                continue
            kind = entry.get('verdict')
            if kind not in VERDICTS or (kind == 'correction' and not note.strip()):
                continue
            reproducible = kind == 'correction' and reproducible_failure(checks)
            result['new_evidence'] |= record(
                db, f'feedback:{review_id}:{name}:{kind}:{sanitize(note)}', name, version, 'feedback',
                manifest['harness'], str(workspace), run['run_id'], independence(meta), case_id, kind,
                note or f'Explicit reviewer verdict: {kind}', reproducible,
            )
        if result['new_evidence'] or (config.get('activity_v1') is True and result['new_baseline_feedback']):
            pending = evaluation_checkpoint(db, config, 'feedback:' + digest(feedback_path))
    if pending:
        wake(config)
    return result


def hermes_feedback_identity(witness):
    """Keep the original native session and turn identity across profile moves."""
    return sha256(json.dumps(witness, separators=(',', ':')).encode()).hexdigest()


def hermes_import_identity(db, witness, version, case_id, note):
    """Keep legacy receipts in place. Distinguish corrections by retained content, never profile path."""
    legacy = hermes_feedback_identity(witness)
    if witness[-1] != 'correction':
        return legacy
    note = sanitize(note)
    if db.execute("""SELECT 1 FROM evidence WHERE witness=? AND origin='session' AND harness='hermes'
                     AND session=? AND turn=? AND skill=? AND version=? AND case_id IS ?
                     AND kind='correction' AND note=?""",
                  ('hermes-import:' + legacy, witness[1], witness[3], witness[4], version, case_id, note)).fetchone():
        return legacy
    return hermes_feedback_identity([witness, version, case_id, note])


def import_hermes(project, profile, *, completed_session=None, automatic=False):
    """Import current-version conversation evidence from an enrolled Hermes profile."""
    project = Path(project).resolve()
    profile = Path(profile).expanduser().resolve(strict=True)
    target = config_for(project)
    source = config_for(project, hermes_home=profile)
    if (not target or not source or target['root'] != project
            or 'sessions' not in target['sources'] or 'sessions' not in source['sources']):
        if automatic:
            from scripts.learning_profile import wake_profile

            wake_profile(project, profile)
        raise ValueError('Enable session learning in both SkillCraft and the selected Hermes profile for this project')
    if automatic and not source['auto_import']:
        from scripts.learning_profile import wake_profile

        wake_profile(project, profile)
        raise ValueError('Automatic import requires explicit enrollment of this Hermes profile')

    journal = source['state'] / 'journal.sqlite'
    if journal.resolve() != journal:
        raise ValueError('The Hermes journal must be inside the selected profile')
    counts = {'imported': 0, 'duplicates': 0, 'skipped': 0}
    learns_unbound = target.get('automation') is not None and source.get('automation') is not None
    if learns_unbound:
        counts['observations'] = 0
    from scripts.learning_journal_hermes import mirror, reconcile_owner, shared_session

    try:
        journal.stat()
    except FileNotFoundError:
        if (target['state'] / 'journal.sqlite').is_file():
            with connection(target) as db:
                reconcile_owner(db, None, source)
        return counts
    if not journal.is_file():
        raise ValueError('The Hermes journal must be a regular file')

    versions = {}
    imported = sha256()
    checkpoint = False
    with closing(sqlite3.connect(journal.as_uri() + '?mode=ro', uri=True, timeout=10)) as hermes:
        hermes.row_factory = sqlite3.Row
        hermes.execute('BEGIN')
        source_tables = {row[0] for row in hermes.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        rows = hermes.execute("""
            SELECT e.*, a.bindings FROM evidence e
            LEFT JOIN messages a
              ON a.harness=e.harness AND a.session=e.session AND a.turn=e.turn AND a.role='assistant'
            WHERE e.harness='hermes' AND e.origin='session' AND (? IS NULL OR e.session=?)
            ORDER BY e.id
        """, (completed_session, completed_session))
        with connection(target) as db:
            activity_enabled = (automatic and target.get('activity_v1') is True
                                and source.get('activity_v1') is True and source.get('auto_import') is True
                                and (target.get('automation') or {}).get('reflect') is True
                                and (source.get('automation') or {}).get('reflect') is True
                                and 'hermes_activity_turns' in source_tables)
            if activity_enabled:
                from scripts.learning_home import import_profile_routes

                # Periodic schema initialization can have opened a transaction.
                # Commit that setup before reserving the import transaction.
                db.commit()
                db.execute('BEGIN IMMEDIATE')
            if not reconcile_owner(db, hermes, source):
                return {**counts, 'skipped': 1, 'reason': 'duplicate_profile'}
            if activity_enabled:
                import_profile_routes(db, hermes, completed_session, project, profile)
            has_observations = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                               "AND name='observations'").fetchone())
            new_observation_start = (db.execute('SELECT COALESCE(MAX(id),0) FROM observations').fetchone()[0]
                                     if has_observations else 0)
            imported_sessions = set()
            corrections = {}
            for entry in rows:
                try:
                    witness = json.loads(entry['witness'])
                    bound = json.loads(entry['bindings'] or '{}')
                except (TypeError, ValueError):
                    counts['skipped'] += 1
                    continue
                name, version, kind = entry['skill'], entry['version'], entry['kind']
                source_settings = source['skills'].get(name)
                target_settings = target['skills'].get(name)
                if (not source_settings or not target_settings
                        or not same_approved_source(source_settings, target_settings)
                        or selected_version(target, name, versions) != version
                        or not isinstance(bound, dict) or bound.get(name) != version
                        or kind not in VERDICTS or not isinstance(witness, list) or len(witness) != 6
                        or not isinstance(witness[2], str) or not witness[2]
                        or witness != ['hermes', entry['session'], witness[2], entry['turn'], name, kind]):
                    counts['skipped'] += 1
                    continue
                completed = hermes.execute(
                    """SELECT COUNT(*)=2 FROM messages WHERE harness='hermes' AND session=? AND turn=?
                       AND role IN ('user','assistant')""",
                    (entry['session'], witness[2]),
                ).fetchone()[0]
                if not completed and 'hermes_recovered_feedback' in source_tables:
                    completed = hermes.execute(
                        'SELECT 1 FROM hermes_recovered_feedback WHERE session=? AND turn=? AND target=?',
                        (entry['session'], witness[2], entry['turn']),
                    ).fetchone()
                if not completed:
                    counts['skipped'] += 1
                    continue
                reproduction = None
                if kind == 'correction':
                    reproduction = db.execute(
                        """SELECT independent FROM evidence WHERE skill=? AND version=? AND case_id=?
                           AND origin='ab' AND kind='failure' AND reproducible=1 ORDER BY id LIMIT 1""",
                        (name, version, entry['case_id']),
                    ).fetchone()
                identity = hermes_import_identity(db, witness, version, entry['case_id'], entry['note'])
                if learns_unbound and kind == 'correction':
                    key = (entry['session'], entry['turn'], witness[2], name, version, entry['case_id'])
                    corrections[key] = (identity, sanitize(entry['note']))
                imported_sessions.add(entry['session'])
                if record(db, f'hermes-import:{identity}', name, version, 'session', 'hermes',
                          entry['session'], entry['turn'],
                          reproduction['independent'] if reproduction else entry['independent'],
                          entry['case_id'], kind, entry['note'], bool(reproduction)):
                    counts['imported'] += 1
                    imported.update(identity.encode())
                else:
                    counts['duplicates'] += 1
            # Only a receipt admitted by the checks above may supply the
            # rest of a correction beyond the observation preview.
            if learns_unbound and {'observations', 'observed_turns'} <= source_tables:
                from scripts.learning_batch import due
                from scripts.learning_observations import import_observations, with_hermes_note
                source_profile = sha256(str(source['state']).encode()).hexdigest()
                counts['observations'] = import_observations(db, hermes, completed_session, target,
                                                            source_profile=source_profile,
                                                            automatic=automatic,
                                                            corrections=corrections,
                                                            imported_sessions=imported_sessions)
                if not activity_enabled:
                    checkpoint |= (counts['observations'] > 0 or automatic) and due(db, target['automation'])
                if activity_enabled:
                    allowed_turns = {row[0] for row in hermes.execute(
                        'SELECT turn FROM hermes_activity_turns WHERE session=?', (completed_session,))}
                    from scripts.learning_after_turn import enqueue_observations
                    imported_rows = db.execute("SELECT * FROM observations WHERE id>? AND harness='hermes' "
                                               "AND session=? ORDER BY id",
                                               (new_observation_start, completed_session)).fetchall()
                    from scripts.learning_automation import options

                    triggers = options(target['automation'], 'after_turn')
                    eligible = [with_hermes_note(db, r) for r in imported_rows
                                if triggers['on_correction'] or r['kind'] != 'correction']
                    queued = (enqueue_observations(db, eligible, allowed_hermes_turns=allowed_turns)
                              if triggers['enabled'] else [])
                    if queued:
                        from scripts.learning_after_turn import budget_available
                        checkpoint |= budget_available(db)
                if (automatic and source['automation'].get('reflect') is True
                        and target['automation'].get('reflect') is True):
                    from scripts.learning_after_turn import budget_available
                    from scripts import learning_experience

                    if counts['observations']:
                        learning_experience.enqueue(db, target, after_id=new_observation_start)
                    if learning_experience.pending(db):
                        checkpoint |= budget_available(db)
            if counts['imported'] and not activity_enabled:
                checkpoint |= queue(db, 'hermes-import:' + imported.hexdigest())

            destination = None
            if automatic:
                if not db.in_transaction:
                    db.execute('BEGIN IMMEDIATE')
                destination = shared_session(db, hermes, source, completed_session)
                if activity_enabled:
                    pairs = hermes.execute("""
                        SELECT a.turn, h.tool_calls FROM messages a
                        JOIN messages u ON u.harness=a.harness AND u.session=a.session
                                       AND u.turn=a.turn AND u.role='user'
                        LEFT JOIN hermes_activity_turns h ON h.session=a.session AND h.turn=a.turn
                        WHERE a.harness='hermes' AND a.session=? AND a.role='assistant'
                        ORDER BY a.seq
                    """, (completed_session,))
                else:
                    pairs = hermes.execute("""
                        SELECT a.turn FROM messages a
                        JOIN messages u ON u.harness=a.harness AND u.session=a.session
                                       AND u.turn=a.turn AND u.role='user'
                        WHERE a.harness='hermes' AND a.session=? AND a.role='assistant'
                        ORDER BY a.seq
                    """, (completed_session,))
                from scripts.learning_scheduler import preserve_live_activity

                with preserve_live_activity(db):
                    inserted_messages = 0
                    fresh_turn = False
                    if activity_enabled:
                        for pair in pairs:
                            user_inserted = db.execute(
                                "INSERT OR IGNORE INTO messages(harness,session,turn,role,bindings) "
                                "VALUES ('hermes',?,?, 'user','{}')", (destination, pair['turn']),
                            ).rowcount
                            assistant_inserted = db.execute(
                                "INSERT OR IGNORE INTO messages(harness,session,turn,role,bindings) "
                                "VALUES ('hermes',?,?, 'assistant','{}')", (destination, pair['turn']),
                            ).rowcount
                            inserted_messages += user_inserted + assistant_inserted
                            calls = pair['tool_calls']
                            if (user_inserted and assistant_inserted and type(calls) is int
                                    and 0 <= calls <= 2**31 - 1):
                                fresh_turn = True
                                activity_checkpoint(
                                    db, 'hermes', destination, pair['turn'], message_added=2,
                                    turn_added=True, tool_calls_added=calls,
                                )
                    elif pairs:
                        inserted_messages = db.executemany(
                            "INSERT OR IGNORE INTO messages(harness,session,turn,role,bindings) "
                            "VALUES ('hermes',?,?,?,'{}')",
                            ((destination, pair['turn'], role) for pair in pairs for role in ('user', 'assistant')),
                        ).rowcount
                if inserted_messages and target.get('activity_v1') is None:
                    checkpoint |= queue_message_checkpoint(db)
                if fresh_turn:
                    from scripts.learning_batch import due

                    checkpoint |= due(db, target['automation'], include_catchup=True)
            mirror(db, hermes, source, target, completed_session, destination)
            if automatic and 'followup_starts' in source_tables:
                from scripts.learning_followup_hermes import sync as sync_followup
                sync_followup(db, target, hermes, profile, completed_session)
            if imported_sessions:
                from scripts.learning_followup_holdout import link_imported_sessions
                link_imported_sessions(db, hermes, imported_sessions)
                if counts['imported'] or counts.get('observations'):
                    from scripts.learning_followup_hermes import mark_import
                    mark_import(db, target)
            if automatic and 'model_steps' in source_tables:
                completed_steps = hermes.execute("""
                    SELECT s.turn, s.steps FROM model_steps s
                    JOIN messages a ON a.harness=s.harness AND a.session=s.session
                                   AND a.turn=s.turn AND a.role='assistant'
                    JOIN messages u ON u.harness=s.harness AND u.session=s.session
                                   AND u.turn=s.turn AND u.role='user'
                    WHERE s.harness='hermes' AND s.session=? ORDER BY a.seq
                """, (completed_session,))
                for entry in completed_steps:
                    if type(entry['steps']) is int and 0 < entry['steps'] <= 2**31 - 1:
                        checkpoint |= add_model_steps(db, 'hermes', destination, entry['turn'],
                                                      entry['steps'], schedule=target.get('activity_v1') is None)
    if checkpoint:
        wake(target)
    if automatic:
        from scripts.learning_home import dispatch
        from scripts.learning_profile import wake_profile

        from scripts.learning_automation import permits

        if activity_enabled and permits(source, 'background') and permits(target, 'background'):
            dispatch(target)
        wake_profile(project, profile)
    return counts


def recover_hermes(project, profile, *, session, items):
    project = Path(project).resolve()
    source = config_for(project, hermes_home=profile)
    if not source or source['root'] != project or 'sessions' not in source['sources']:
        raise ValueError('Enable session learning in this Hermes profile and use its approved project root')
    if not isinstance(session, str) or not session or not isinstance(items, list):
        raise ValueError('History recovery requires one native Hermes session and a list of observations')
    counts = {'recorded': 0, 'duplicates': 0, 'skipped': 0}
    if not items:
        return counts
    journal = source['state'] / 'journal.sqlite'
    if journal.resolve() != journal or not journal.is_file():
        raise ValueError('History recovery requires verified observations in this Hermes profile journal')
    versions = {}
    with connection(source) as db:
        db.execute('BEGIN IMMEDIATE')
        for item in items:
            if not isinstance(item, dict):
                counts['skipped'] += 1
                continue
            values = [item.get(field) for field in ('target_turn', 'feedback_turn', 'feedback',
                                                   'reply_uid_sha256', 'final_reply_uid')]
            if not all(isinstance(value, str) and value for value in values):
                counts['skipped'] += 1
                continue
            target, prompt_uid, feedback, uid, final_uid = values
            kind = classify(feedback)
            if not kind or not re.fullmatch(r'[0-9a-f]{64}', uid):
                counts['skipped'] += 1
                continue
            prior = db.execute("""
                SELECT a.bindings FROM hermes_replies r
                JOIN messages a ON a.harness='hermes' AND a.session=r.session
                               AND a.turn=r.turn AND a.role='assistant'
                JOIN messages u ON u.harness='hermes' AND u.session=r.session
                               AND u.turn=r.turn AND u.role='user'
                WHERE r.session=? AND r.turn=? AND r.uid=?
            """, (session, target, uid)).fetchone()
            bound = json.loads(prior['bindings']) if prior else {}
            if not isinstance(bound, dict) or not bound or any(
                selected_version(source, name, versions) != version for name, version in bound.items()
            ):
                counts['skipped'] += 1
                continue
            if db.execute("SELECT 1 FROM evidence WHERE harness='hermes' AND session=? AND turn=? AND kind=?",
                          (session, target, kind)).fetchone():
                counts['duplicates'] += 1
                continue
            turn = 'history:' + sha256(prompt_uid.encode()).hexdigest()
            inserted = db.execute('INSERT OR IGNORE INTO hermes_recovered_feedback VALUES (?,?,?,?)',
                                  (session, turn, target, sha256(final_uid.encode()).hexdigest())).rowcount
            if inserted and record_feedback(db, 'hermes', session, turn, target, feedback):
                counts['recorded'] += 1
            elif inserted:
                db.execute('DELETE FROM hermes_recovered_feedback WHERE session=? AND turn=?', (session, turn))
                counts['skipped'] += 1
            else:
                counts['duplicates'] += 1
    target = config_for(project)
    if target and 'sessions' in target['sources']:
        counts['import'] = import_hermes(project, profile, completed_session=session)
    return counts


def linked_root_preview(config, raw):
    from scripts.learning_selection import linked_root_candidates

    pins = {name: relative_path(opts['source']).as_posix() for name, opts in raw.get('skills', {}).items()
            if 'source' in opts}
    candidates = linked_root_candidates(
        config['root'], scope=config['scope'], linked_skill_roots=config['linked_skill_roots'],
        hermes_home=config['hermes_skill_home'], exclude=raw.get('exclude', ()), pins=pins,
    )
    entries = [{'root': str(root), 'links': [{'source': source, 'target': str(target)}
                                            for source, target in links]}
               for root, links in candidates.items()]
    version = sha256(json.dumps([config['fingerprint'], entries], sort_keys=True).encode()).hexdigest()
    return {'candidates': entries, 'preview_sha256': version}


def prompt_linked_roots(entries):
    if not entries:
        return []
    print('Approve linked skill directories for read-only learning:', file=sys.stderr)
    for index, entry in enumerate(entries, 1):
        print(f"  {index}. {entry['root']!r}", file=sys.stderr)
        for link in entry['links']:
            print(f"     {link['source']!r} -> {link['target']!r}", file=sys.stderr)
    print('Enter directory numbers separated by commas or spaces, or press Enter to skip: ',
          end='', file=sys.stderr, flush=True)
    try:
        answer = sys.stdin.readline()
    except KeyboardInterrupt as error:
        raise ValueError('Learning enrollment cancelled') from error
    if not answer:
        raise ValueError('Learning enrollment cancelled')
    try:
        choices = [int(token) for token in answer.replace(',', ' ').split()]
    except ValueError as error:
        raise ValueError('Choose one or more directory numbers from the preview') from error
    if any(index < 1 or index > len(entries) for index in choices):
        raise ValueError('Choose one or more directory numbers from the preview')
    return [entries[index - 1]['root'] for index in choices]


@contextmanager
def enrollment_lock(root, *, initial=False):
    import fcntl

    # The first enrollment must coordinate with recovery even before the
    # configuration directory or managed enrollment record exists.
    directory = root if initial else root / CONFIG.parent
    fd = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def enrollment_file(path, contents, mode):
    from tempfile import NamedTemporaryFile

    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), mode)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink()
            raise
    return temporary


def write_enrollment(changes, verify):
    """Stage writes on their respective filesystems and restore on ordinary failure."""
    staged = []
    installed = []
    try:
        for path, original, contents in changes:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            mode = original[1] if original else 0o600
            staged.append((path, original, (contents, mode), enrollment_file(path, contents, mode)))
        verify()
        for path, original, value, temporary in staged:
            if read_regular(path) != original:
                raise ValueError(f'Learning enrollment changed during enable: {path}')
            temporary.replace(path)
            installed.append((path, original, value))
    except (OSError, ValueError, KeyboardInterrupt):
        for path, original, value in reversed(installed):
            if read_regular(path) != value:
                continue
            if original is None:
                path.unlink()
            else:
                backup = enrollment_file(path, *original)
                try:
                    backup.replace(path)
                finally:
                    backup.unlink(missing_ok=True)
        raise
    finally:
        for _, _, _, temporary in staged:
            temporary.unlink(missing_ok=True)


def _commit_enrollment(config, home, changes, verify):
    """Bind a possible timer transfer to the file selected before approval."""
    if home is None:
        write_enrollment(changes, verify)
        return None
    from scripts.learning_profile import profile_context
    from scripts.learning_scheduler import timer_target

    selected = profile_context(config['root'], home)
    write_enrollment(changes, verify)
    if selected:
        return timer_target({**selected, 'fingerprint': config['fingerprint']}, profile_only=True)
    return None


def enroll_automatic_policy(project, harness, model, *, hermes_home=None, register=False):
    from scripts.learning_automation import automatic_policy, parse_automation

    root = project.resolve(strict=True)
    if not root.is_dir():
        raise ValueError('Enable Learning from a project or home directory')
    project_id = project_identity(root, state=learning_state(root))
    scope = 'home' if root == Path.home().resolve() else 'project'
    raw = automatic_policy(scope, harness, model)
    if harness == 'hermes':
        from scripts.hermes_runner import selected_profile

        hermes_home = hermes_home.resolve() if hermes_home is not None else selected_profile()
        raw['automation']['harnesses']['hermes']['home'] = str(hermes_home)
        if scope == 'home' and hermes_home != root and hermes_home.is_relative_to(root):
            raw['hermes_skill_home'] = hermes_home.relative_to(root).as_posix()
    elif hermes_home is not None:
        raise ValueError('A Hermes profile requires the Hermes harness for automatic enrollment')
    contents = (json.dumps(raw, ensure_ascii=False, indent=2) + '\n').encode()
    state = learning_state(root)
    config = {
        'root': root, 'scope': scope, 'state': state, 'selection': 'all', '_project_identity': project_id,
        'fingerprint': sha256(contents).hexdigest(), 'automation': parse_automation(raw),
        'skills': selected_skills(root, raw, scope, 'all', hermes_home=hermes_home),
    }
    approval = (json.dumps(approval_record(config), ensure_ascii=False) + '\n').encode()

    def verify():
        if read_learning_config(root) is not None:
            raise ValueError('An existing Learning policy must be edited explicitly, then re-enabled')

    with enrollment_lock(root, initial=True):
        (root / CONFIG.parent).mkdir(mode=0o700, exist_ok=True)
    with enrollment_lock(root):
        verify()
        marker = state / 'enabled'
        changes = [(root / CONFIG, None, contents), (marker, read_regular(marker), approval)]
        result = {'enabled': str(root), 'journal': str(state)}
        if hermes_home is not None:
            profile_state = learning_state(root, hermes_home)
            bind_project(root, profile_state, project_identity(root, state=profile_state))
            marker = profile_state / 'enabled'
            grants = json.loads(approval)
            enrollment = {'config_sha256': config['fingerprint'], 'auto_import': True,
                          'activity_v1': grants.get('activity_v1') is True,
                          'continuous_v1': grants.get('continuous_v1') is True}
            changes.append((marker, read_regular(marker), (json.dumps(enrollment) + '\n').encode()))
            result.update(hermes_journal=str(profile_state), auto_import=True)
        renewal = _commit_enrollment(config, hermes_home, changes, verify)
    if register:
        register_enrollment(project, hermes_home, result, renewal=renewal)
    return result


def hermes_approval_status(project, hermes_home):
    """Report shared and selected-profile approvals against the live policy hash."""
    import shlex

    path = Path(project).resolve(strict=True)
    home = Path(hermes_home).resolve()
    source = learning_policy_source(path, allow_defaults=False)
    if source is not None:
        root, snapshot, _ = source
        current_hash = sha256(snapshot[0]).hexdigest()
    else:
        from scripts.learning_defaults import default_snapshot, native_root

        root = native_root(path)
        snapshot = default_snapshot(root)
        current_hash = sha256(snapshot[0]).hexdigest() if snapshot else None
        if snapshot is not None:
            shared = config_for(root, trusted_internal=True)
            profile = config_for(root, hermes_home=home, trusted_internal=True)
            return {
                'root': str(root), 'policy_sha256': current_hash,
                'shared_approval': {'status': 'managed' if shared else 'disabled',
                                    'reason': 'Native Learning enrollment in user state',
                                    'config_sha256': current_hash},
                'profile_approval': {'status': 'managed' if profile else 'inactive',
                                     'reason': 'Native enrollment for the selected Hermes profile',
                                     'config_sha256': current_hash if profile else None,
                                     'auto_import': bool(profile and profile.get('auto_import'))},
                'remedial_command': None,
            }

    def inspect(marker_path, *, profile_marker=False):
        try:
            marker = read_regular(marker_path)
            if marker is None:
                return {'status': 'missing', 'reason': 'no approval record', 'config_sha256': None}
            value = json.loads(marker[0])
            digest = value.get('config_sha256') if isinstance(value, dict) else value
            if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
                return {'status': 'invalid', 'reason': 'approval record has no valid SHA-256',
                        'config_sha256': None}
            details = {}
            if profile_marker:
                auto_import = value.get('auto_import', False) if isinstance(value, dict) else False
                if type(auto_import) is not bool:
                    return {'status': 'invalid', 'reason': 'profile auto_import setting is invalid',
                            'config_sha256': None}
                details['auto_import'] = auto_import
            state = 'current' if digest == current_hash else 'stale'
            reason = 'approved hash matches current policy' if state == 'current' else \
                     'approved hash differs from current policy hash'
            return {'status': state, 'reason': reason, 'config_sha256': digest, **details}
        except (OSError, ValueError, TypeError):
            return {'status': 'invalid', 'reason': 'approval record cannot be read or parsed',
                    'config_sha256': None}

    project_identity(root, state=learning_state(root, home))
    shared = inspect(learning_state(root) / 'enabled')
    profile = inspect(learning_state(root, home) / 'enabled', profile_marker=True)
    prefix = f'HERMES_HOME={shlex.quote(str(home))} hermes skillcraft enable {shlex.quote(str(root))}'
    if shared['status'] == profile['status'] == 'stale':
        remedy = prefix + ' --refresh-profile'
    else:
        commands = []
        if shared['status'] != 'current':
            commands.append(f'"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" '
                            f'enable {shlex.quote(str(root))}')
        # Re-enrolling a current profile without --auto-import would disconnect its queue.
        if profile['status'] != 'current':
            commands.append(prefix + (' --auto-import' if profile.get('auto_import') is True else ''))
        remedy = ' && '.join(commands) or None
    return {
        'root': str(root), 'policy_sha256': current_hash,
        'shared_approval': shared, 'profile_approval': profile,
        'remedial_command': remedy,
    }


def enable_learning(args, home):
    harness, model = getattr(args, 'harness', None), getattr(args, 'model', None)
    refresh_profile = getattr(args, 'refresh_profile', False)
    if refresh_profile and (harness or model):
        raise ValueError('--refresh-profile cannot be combined with model enrollment')
    if harness or model:
        if (not (harness and model) or (home is not None or args.auto_import) and harness != 'hermes'
                or args.preview_linked_roots or args.approve_linked_root or args.linked_roots_preview_sha256):
            raise ValueError('Use enable PATH --harness HARNESS --model MODEL to enroll a new policy')
        return enroll_automatic_policy(args.project, harness, model, hermes_home=home, register=True)
    config = config_for(args.project, enrolling=True, hermes_home=home)
    if not config:
        raise ValueError('Project learning is not enabled')
    root = config['root']
    if args.project.resolve() != root:
        raise ValueError('Enable learning from the project root')
    if home is not None and 'sessions' not in config.get('configured_sources', config['sources']):
        raise ValueError('Hermes requires sessions in the learning sources')
    if args.auto_import and home is None:
        raise ValueError('Use hermes skillcraft enable to enroll a source profile for automatic import')
    if refresh_profile and home is None:
        raise ValueError('--refresh-profile is available only through the Hermes profile CLI')
    if refresh_profile and (args.harness or args.model or args.preview_linked_roots
                            or args.approve_linked_root or args.linked_roots_preview_sha256):
        raise ValueError('--refresh-profile cannot be combined with model enrollment or linked-root approval')
    preview_only = args.preview_linked_roots
    roots = args.approve_linked_root
    if bool(roots) != (args.linked_roots_preview_sha256 is not None):
        raise ValueError('--approve-linked-root requires --linked-roots-preview-sha256 and vice versa')
    if (preview_only or roots) and config['selection'] != 'all':
        raise ValueError('Linked root confirmation requires selection all')
    if preview_only and args.auto_import:
        raise ValueError('Preview does not change Hermes auto-import. Omit --auto-import.')

    snapshot = read_learning_config(root)
    if snapshot is None or sha256(snapshot[0]).hexdigest() != config['fingerprint']:
        raise ValueError('Learning configuration changed. Run enable again.')
    raw = json.loads(snapshot[0])
    interactive = config['selection'] == 'all' and sys.stdin.isatty() and sys.stderr.isatty()
    preview = linked_root_preview(config, raw) if preview_only or roots or interactive else None
    if preview_only:
        return preview
    if roots:
        if args.linked_roots_preview_sha256 != preview['preview_sha256']:
            raise ValueError('Linked root preview changed. Preview again before approving directories.')
    elif interactive:
        roots = prompt_linked_roots(preview['candidates'])
    entries = [entry for entry in preview['candidates'] if entry['root'] in roots] if roots else []
    if {entry['root'] for entry in entries} != set(roots):
        raise ValueError('Approve only absolute directories listed in the current preview')

    original_config = config

    def verify():
        if read_learning_config(root) != snapshot:
            raise ValueError('Learning configuration changed. Run enable again.')
        if entries and linked_root_preview(original_config, raw) != preview:
            raise ValueError('Linked root preview changed. Preview again before approving directories.')

    shared_state = learning_state(root)
    with enrollment_lock(root):
        verify()
        shared_config = config
        if refresh_profile:
            shared_config = config_for(root, enrolling=True)
            if (not shared_config or shared_config['root'] != root
                    or shared_config['fingerprint'] != config['fingerprint']):
                raise ValueError('Shared Learning policy differs from the selected Hermes profile policy')
        shared_path = shared_state / 'enabled'
        shared_original = read_regular(shared_path) if home is not None and (entries or args.auto_import) else None
        shared = matching_marker(shared_original, config['fingerprint'])
        profile_path = config['state'] / 'enabled'
        profile_original = read_regular(profile_path)
        if refresh_profile:
            # This explicit operation reapproves the current shared policy for
            # the already-connected profile. Missing or revoked markers require
            # the ordinary enrollment path instead of silently restoring trust.
            shared_original = read_regular(shared_path)
            profile_original = read_regular(profile_path)
            def prior_digest(contents):
                if contents is None:
                    return None
                try:
                    value = json.loads(contents[0])
                    digest = value.get('config_sha256') if isinstance(value, dict) else value
                except (ValueError, TypeError):
                    return None
                return digest if isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest) else None

            prior_shared = prior_digest(shared_original)
            try:
                prior_profile = json.loads(profile_original[0]) if profile_original else None
            except (ValueError, TypeError):
                prior_profile = None
            if prior_shared is None or not isinstance(prior_profile, dict) or prior_digest(profile_original) is None:
                raise ValueError('Profile refresh requires existing shared and Hermes approvals; enroll missing approvals explicitly first')
            if type(prior_profile.get('auto_import', False)) is not bool:
                raise ValueError('Existing Hermes profile approval is invalid; enroll the profile explicitly')
            if not args.auto_import:
                args.auto_import = prior_profile.get('auto_import', False)
        if args.auto_import and shared is None and not refresh_profile:
            raise ValueError('Enable regular SkillCraft session learning before automatic import')
        changes = []
        if entries:
            approved_roots = [str(path) for path in config['linked_skill_roots']]
            approved_roots.extend(entry['root'] for entry in entries)
            updated = {**raw, 'linked_skill_roots': approved_roots}
            linked_roots = configured_linked_roots(updated, config['selection'])
            skills = selected_skills(root, updated, config['scope'], config['selection'], linked_roots,
                                     hermes_home=config['hermes_skill_home'])
            for entry in entries:
                for link in entry['links']:
                    name = Path(link['source']).name
                    target = approved_link_target(root, link['source'], linked_roots)
                    if (target is None or str(target) != link['target'] or name not in skills
                            or skill_source({**config, 'linked_skill_roots': linked_roots}, skills[name]) != target):
                        raise ValueError(f"Linked skill is no longer eligible or has an ambiguous source: {link['source']}")
            contents = (json.dumps(updated, ensure_ascii=False, indent=2) + '\n').encode()
            config = {**config, 'fingerprint': sha256(contents).hexdigest(),
                      'linked_skill_roots': linked_roots, 'skills': skills}
            changes.append((root / CONFIG, snapshot, contents))
            if shared is not None:
                # Enrollment from Hermes cannot authorize model inputs for the shared worker.
                refreshed = {**shared, 'config_sha256': config['fingerprint']}
                changes.append((shared_path, shared_original, (json.dumps(refreshed) + '\n').encode()))

        marker = config['state'] / 'enabled'
        if home is None or refresh_profile:
            approval = approval_record(shared_config if refresh_profile else config,
                                       previous=shared_original if refresh_profile else profile_original)
            if refresh_profile:
                changes.append((shared_path, shared_original,
                                (json.dumps(approval, ensure_ascii=False) + '\n').encode()))
        else:
            approval = {'config_sha256': config['fingerprint'], 'auto_import': args.auto_import}
            if (args.auto_import and shared is not None and shared.get('activity_v1') is True
                    and config.get('automation') is not None
                    and config['automation'].get('reflect') is True):
                approval['activity_v1'] = True
                approval['continuous_v1'] = bool(shared.get('continuous_v1'))
        if home is None:
            changes.append((marker, read_regular(marker), (json.dumps(approval, ensure_ascii=False) + '\n').encode()))
        else:
            bind_project(root, config['state'], config['_project_identity'])
            profile_approval = {'config_sha256': config['fingerprint'], 'auto_import': args.auto_import}
            if args.auto_import and approval.get('activity_v1') is True:
                profile_approval['activity_v1'] = True
                profile_approval['continuous_v1'] = bool(approval.get('continuous_v1'))
            changes.append((marker, profile_original if refresh_profile else read_regular(marker),
                            (json.dumps(profile_approval, ensure_ascii=False) + '\n').encode()))

        def verify_all():
            verify()
            if refresh_profile:
                if read_regular(shared_path) != shared_original or read_regular(marker) != profile_original:
                    raise ValueError('Learning approval changed during Hermes profile refresh')

        renewal = _commit_enrollment(config, home if args.auto_import else None, changes, verify_all)
    result = {'enabled': str(root), 'journal': str(config['state'])}
    register_enrollment(args.project, home, result, renewal=renewal)
    return result


def candidate_action(args, config):
    from scripts.harness import resolve_harness
    from scripts.learning_candidates import (
        apply_candidate, load_candidate, native_catalog_probe, rollback_candidate, stage_candidate, verify_candidate,
    )

    root = config['root']
    state = config['state']
    home_root = root if config['scope'] == 'home' else None
    collision_roots = [root / path for path in ('.agents/skills', '.codex/skills', '.opencode/skills',
                                                'opencode/skills', '.hermes/skills', '.config/opencode/skills')]
    if config.get('hermes_skill_home'):
        collision_roots.append(config['hermes_skill_home'] / 'skills')
    if args.command == 'stage':
        draft = args.draft.resolve(strict=True)
        source = None
        if args.source:
            supplied = args.source if args.source.is_absolute() else Path.cwd() / args.source
            source = local_path(root, supplied.absolute().relative_to(root).as_posix(), directory=True)
        bind_project(root, state, config.get('_project_identity'))
        return stage_candidate(content_path=draft, state_dir=state, project_root=root, name=draft.name,
                               kind='revision' if source else 'new', source_path=source,
                               collision_roots=collision_roots, home_root=home_root)
    candidate_id = args.candidate
    if args.command == 'verify-now':
        candidate, _ = load_candidate(candidate_id=candidate_id, state_dir=state)
        if candidate.get('status', '').startswith('applied'):
            raise ValueError('Prepare a new candidate to re-evaluate an applied version')
        if candidate.get('lesson'):
            from scripts.learning_reflection import require_independent_review
            require_independent_review(config, candidate, args.evals)
        previous = os.environ.get(INTERNAL)
        os.environ[INTERNAL] = '1'
        try:
            result = verify_candidate(candidate_id=candidate_id, state_dir=state, evals=args.evals,
                                      workspace=args.workspace, model=args.model, harness=resolve_harness(args.harness),
                                      repeats=args.repeats, timeout=args.timeout, judge_model=args.judge_model)
        finally:
            if previous is None:
                os.environ.pop(INTERNAL, None)
            else:
                os.environ[INTERNAL] = previous
        return {key: result[key] for key in ('candidate', 'trusted_pass', 'reason')}
    candidate, _ = load_candidate(candidate_id=candidate_id, state_dir=state)
    settings = config.get('skills', {}).get(candidate['name'], {})
    enrolled_source = None
    if candidate.get('requires_manual_apply') and settings:
        from scripts.learning_worker import source_identity

        live, linked = source_identity(config, settings)
        if not linked and str(live) == candidate['source_path']:
            enrolled_source = live
    if args.command == 'apply':
        from scripts.learning_worker import approved_runner

        tests = []
        snapshot = read_learning_config(root) if config.get('fingerprint') else None
        if snapshot is not None and sha256(snapshot[0]).hexdigest() == config.get('authored_fingerprint', config['fingerprint']):
            policy = json.loads(snapshot[0])
            # A new skill is not yet discoverable by selection=all. Its approved
            # defaults and same-name override are already bound to this policy.
            if candidate['kind'] == 'new' and config.get('selection') == 'all':
                settings = {**policy.get('defaults', {}), **policy.get('skills', {}).get(candidate['name'], {})}
            tests = settings.get('tests', [])
        harness = resolve_harness(required=False)
        probe = None
        if harness:
            runtime = settings.get('harnesses', {}).get(harness) or (
                config.get('automation') or {}).get('harnesses', {}).get(harness, {})

            def probe(target, *, harness):
                with approved_runner(config, harness, runtime, skill_name=candidate['name']):
                    return native_catalog_probe(root, harness)(target, harness=harness)

        return apply_candidate(candidate_id=candidate_id, state_dir=state, project_root=root, manual=True,
                               home_root=home_root, collision_roots=collision_roots, allowed_tests=tests,
                               catalog_probe=probe, harness=harness, enrolled_source=enrolled_source)
    return rollback_candidate(candidate_id=candidate_id, state_dir=state, enrolled_source=enrolled_source)


def candidate_config(project):
    root = Path(project).resolve(strict=True)
    if not root.is_dir():
        raise ValueError('Choose an existing project directory')
    state = learning_state(root)
    return {'root': root, 'state': state, '_project_identity': project_identity(root, state=state),
            'scope': 'home' if root == Path.home().resolve() else 'project'}


def verify_artifact(project, harness=None, session=None, turn=None, *, topic=None, case_id=None, inspect=None):
    """Verify either a captured native turn or an explicit standalone approved case."""
    config = config_for(project)
    if not config or config.get('automation') is None or 'sessions' not in config['sources']:
        raise ValueError('Artifact verification requires enrolled session automation')
    from scripts.learning_observations import verify_saved_artifact
    native = (harness, session, turn)
    if any(value is not None for value in native):
        if inspect is not None:
            raise ValueError('Artifact inspection requires the standalone form')
        if not all(value is not None for value in native) or harness not in HARNESSES or topic is not None:
            raise ValueError('Native verification requires harness, session and turn, without --topic')
        with connection(config) as db:
            return verify_saved_artifact(db, config, harness, session, turn, case_id=case_id)
    if not isinstance(topic, str) or not topic or not isinstance(case_id, str) or not case_id:
        raise ValueError('Standalone verification requires an approved --topic and --case')
    if inspect is not None:
        if inspect not in ('before', 'after'):
            raise ValueError('Artifact inspection phase must be before or after')
        from scripts.learning_observations import inspect_standalone_artifact
        return inspect_standalone_artifact(config, topic, case_id, inspect)
    from scripts.learning_observations import verify_standalone_artifact
    with connection(config) as db:
        return verify_standalone_artifact(db, config, topic, case_id)


def _published_comparison(config, state, record):
    """Only status can read sealed pairs for this enrolled publication."""
    from scripts.learning_controlled import publication_comparison

    name = record.get('name')
    if (record.get('status') not in ('applied_checked', 'applied_verified')
            or not isinstance(name, str) or name in config.get('excluded_skills', ())):
        return None
    settings = config.get('skills', {}).get(name)
    if not settings or 'linked_target' in settings:
        return None
    try:
        path = str(skill_source(config, settings))
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        return None
    if record.get('target_path') != path or (record.get('kind') == 'revision' and record.get('source_path') != path):
        return None
    return publication_comparison(state, record)


def staged_candidates(state, *, limit=20, assessment=None, recheck=None, publication_times=False):
    root = state / 'candidates'
    if not root.is_dir() or root.is_symlink():
        return []
    records = []
    for directory in root.iterdir():
        if recheck is not None:
            recheck()
        if not directory.is_dir() or directory.is_symlink():
            continue
        try:
            snapshot = read_regular(directory / 'candidate.json')
            if recheck is not None:
                recheck()
            record = json.loads(snapshot[0]) if snapshot else {}
            if not isinstance(record, dict) or record.get('id') != directory.name:
                continue
            details = {key: record.get(key) for key in
                       ('id', 'name', 'kind', 'status', 'candidate_hash', 'source_hash', 'created_at', 'catalog')}
            source = record.get('source_path') or record.get('target_path')
            if isinstance(source, str):
                from scripts.learning_journal import _digest

                details['source_id'] = _digest(source)
            if record.get('basic_checks'):
                details['basic_checks'] = record['basic_checks']
            if record.get('code_verification'):
                details['code_verification'] = record['code_verification']
            if record.get('requires_manual_apply'):
                details['requires_manual_apply'] = True
            if record.get('lesson'):
                details['lesson'] = record['lesson']
                diff = directory / 'lesson-diff.json'
                if diff.is_file() and not diff.is_symlink():
                    details['lesson_diff'] = str(diff)
            verification = record.get('verification') or {}
            details['verification'] = {key: verification.get(key) for key in
                                       ('trusted_pass', 'reason', 'workspace')}
            if assessment and (comparison := _published_comparison(assessment, state, record)):
                details['publication_comparison'] = comparison
            if (assessment or publication_times) and (record.get('publication') is not None
                                                       or record.get('promotion') is not None):
                from scripts.learning_publications import publication_window_ms

                details['publication_ms'] = publication_window_ms(record)
                if publication_times and record.get('periodic_problem') and isinstance(record.get('publication'), dict):
                    details['periodic_problem'] = record['periodic_problem']
                    details['publication_origin'] = record['publication'].get('origin')
            records.append(details)
        except (OSError, TypeError, ValueError):
            continue
    return sorted(records, key=lambda item: item['created_at'] or 0, reverse=True)[:limit]


def native_inventory(project, harness, model=None, *, include_home=False, codex_home=None,
                     hermes_home=None, hermes_session=None):
    from scripts.learning_defaults import enroll_native_scope

    root = enroll_native_scope(project, harness, model, codex_home=codex_home, hermes_home=hermes_home)
    config = config_for(root, hermes_home=hermes_home)
    if not config or config['root'] != root:
        raise ValueError('Learning is disabled or requires a current enrollment')
    if 'sessions' not in config['sources']:
        raise ValueError('This Learning scope does not include sessions')
    models = (config['automation'] or {}).get('harnesses', {})
    codex_profile = models.get('codex', {}).get('codex_home')
    if config['managed_defaults'] and codex_home is not None and codex_profile not in (None, str(codex_home.resolve())):
        raise ValueError('Default Learning is enrolled in another Codex profile')
    if include_home or root == Path.home().resolve():
        from scripts.learning_scheduler import reconcile_home

        try:
            if root != Path.home().resolve():
                enroll_native_scope(Path.home(), harness, model, codex_home=codex_home, hermes_home=hermes_home)
            reconcile_home(codex_home=codex_home, hermes_home=hermes_home)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            # A separate Home policy or timer can be unavailable during a project turn.
            pass
    return {'root': str(config['root']), 'versions': source_inventory(config, hermes=hermes_home is not None),
            'managed_defaults': config['managed_defaults'],
            'auto_import': config['auto_import'],
            'automation': bool(config['automation']),
            'models': sorted(models),
            **_hermes_view_inventory(config, hermes_home, hermes_session)}


def _record_hermes_view_receipts(db, session, events):
    for event in events if isinstance(events, list) else ():
        if not isinstance(event, dict) or event.get('completed') is not True:
            continue
        call_id = event.get('id')
        if (not isinstance(call_id, str) or not call_id.strip() or len(call_id) > 256
                or call_id.startswith('unknown:')):
            continue
        call_hash = sha256(call_id.encode()).hexdigest()
        receipt = event.get('skill_view_receipt')
        if (event.get('tool') == 'skill_view' and event.get('status') == 'ok'
                and isinstance(receipt, str) and re.fullmatch(r'[0-9a-f]{64}', receipt)):
            db.execute(
                'INSERT INTO hermes_skill_views(session,call_hash,receipt) VALUES (?,?,?) '
                'ON CONFLICT(session,call_hash) DO UPDATE SET receipt=NULL',
                (session, call_hash, receipt),
            )
        else:
            db.execute('UPDATE hermes_skill_views SET receipt=NULL WHERE session=? AND call_hash=?',
                       (session, call_hash))


def _hermes_view_inventory(config, home, session):
    if home is None or not session or len(session) > 256:
        return {}
    sampling = {}
    if config.get('auto_import') and (config.get('automation') or {}).get('followup_comparisons') is True:
        from scripts.learning_followup_hermes import session_metadata_allowed
        if session_metadata_allowed(config, home):
            sampling['followup_comparisons'] = True
    journal = config['state'] / 'journal.sqlite'
    if journal.is_file() and journal.resolve() == journal:
        try:
            with closing(sqlite3.connect(f'{journal.as_uri()}?mode=ro', uri=True, timeout=1)) as db:
                from scripts.learning_journal_hermes import pending

                rows = db.execute(
                    'SELECT call_hash,receipt FROM hermes_skill_views WHERE session=? ORDER BY rowid DESC LIMIT 256',
                    (session,),
                )
                views = {'skill_view_receipts': dict(rows)}
                return {**sampling, **views, **pending(db, config, session)}
        except sqlite3.OperationalError:
            # A fresh, old, or briefly unavailable journal has no reusable proof.
            pass
    return sampling


HISTORY_IMPORT_WARNING = (
    'Archived dialogue excerpts may still contain passwords, API keys, or other sensitive data after redaction. '
    'Saving this import lets Reflect send those excerpts to the configured LLM provider, now or when queued work runs.'
)


def register_enrollment(project, home, result, *, renewal=None):
    """Only a successful enrollment can add scopes. No journal is needed yet."""
    from scripts import learning_scheduler

    root = Path(result['enabled']).resolve()
    if root != Path(project).resolve():
        return
    profiles = [None]
    if result.get('hermes_journal') and home is None:
        from scripts.hermes_runner import selected_profile
        home = selected_profile()
    if home is not None:
        profiles.append(home.resolve())
    try:
        for profile in profiles:
            config = learning_scheduler._load(root, profile)
            if config:
                learning_scheduler.register(config, renewal=renewal if profile else None)
    except (OSError, ValueError, sqlite3.Error):
        # Approval is already committed and must remain usable by native events.
        result['scheduler_warning'] = 'Registration failed. Check scheduler status and retry enable.'


_SCHEDULED_DEFERRED = object()


def _run_worker(args, home, function, *positional, worker_config=None, **options):
    from scripts import learning_scheduler

    def load_worker():
        if selected := options.get('selected'):
            from scripts.learning_profile import profile_policy
            config = profile_policy(selected)
            return config if learning_scheduler.policy(config) else None
        return learning_scheduler._load(args.project.resolve(), home)

    if args.scheduler:
        if args.lock_fd is None:
            raise ValueError('Scheduled work needs an inherited worker lock')
        # Native hooks can commit new messages while the child starts, even
        # though it already owns worker.lock. Only a dispatched worker waits.
        try:
            worker_config = load_worker()
            if not worker_config and options.get('selected'):
                os.close(args.lock_fd)
                return _SCHEDULED_DEFERRED
            if not worker_config:
                raise ValueError('Scheduled Learning is no longer authorized')
            deferred = learning_scheduler.defer_worker(worker_config)
        except Exception:
            os.close(args.lock_fd)
            raise
        if deferred:
            os.close(args.lock_fd)
            return _SCHEDULED_DEFERRED
    try:
        report = function(*positional, **options)
    except Exception as error:
        if args.scheduler:
            learning_scheduler.record_worker(worker_config, {'error': str(error)}, failed=True)
        raise
    if not args.scheduler and report and worker_config is None:
        try:
            worker_config = load_worker()
        except (OSError, ValueError, sqlite3.Error):
            return report
    learning_scheduler.record_worker(worker_config, report, scheduled=args.scheduler,
                                     recovery_only=args.lock_fd is None)
    return report


def main(argv=None):
    class CommandParser(argparse.ArgumentParser):
        def error(self, message):
            arguments = sys.argv[1:] if argv is None else argv
            if 'import-history' in arguments and '--json' in arguments:
                from scripts.history_report import error_report

                print(json.dumps(error_report(None, 'invalid_arguments')))
                self.exit(2)
            super().error(message)

    cli = CommandParser(description=__doc__)
    cli.add_argument('--hermes-home', type=Path, help=argparse.SUPPRESS)
    cli.add_argument('--hermes-origin', help=argparse.SUPPRESS)
    cli.add_argument('--hermes-journal', type=int, nargs=2, help=argparse.SUPPRESS)
    sub = cli.add_subparsers(dest='command', required=True)
    sub.add_parser('observe', help='Read one native message envelope from stdin')
    tick = sub.add_parser('scheduler-tick', help='Check registered journals once and wake due workers')
    tick.add_argument('--dry-run', action='store_true', help='Report eligibility without writing or starting workers')
    confirm = sub.add_parser('confirm-project', help='Reconnect a restored project to its existing Learning history')
    confirm.add_argument('project', type=Path, help='Original canonical path of the same project')
    agent = sub.add_parser('scheduler-agent', help='Manage the optional per-user macOS scheduler')
    agent.add_argument('action', choices=('install', 'status', 'remove'))
    watch = sub.add_parser('scheduler-watch', help=argparse.SUPPRESS)
    watch.add_argument('descriptor', type=int)
    timer = sub.add_parser('idle-timer', help=argparse.SUPPRESS)
    timer.add_argument('--renewal', action='store_true', help=argparse.SUPPRESS)
    timer.add_argument('project', type=Path)
    timer.add_argument('descriptor', type=int)
    activate = sub.add_parser('native-inventory', help=argparse.SUPPRESS)
    activate.add_argument('project', type=Path)
    activate.add_argument('harness', choices=HARNESSES)
    activate.add_argument('--model')
    activate.add_argument('--include-home', action='store_true')
    activate.add_argument('--codex-home', type=Path, help=argparse.SUPPRESS)
    activate.add_argument('--hermes-session', help=argparse.SUPPRESS)
    verify = sub.add_parser('verify-artifact', help='Recheck captured tool work against approved train checks')
    verify.add_argument('project', type=Path)
    verify.add_argument('harness', nargs='?', choices=HARNESSES)
    verify.add_argument('session', nargs='?')
    verify.add_argument('turn', nargs='?')
    verify.add_argument('--topic', help='Approved automation.cases topic for standalone no-hooks verification')
    verify.add_argument('--case', dest='case_id', help='Require this exact approved case ID')
    verify.add_argument('--inspect', choices=('before', 'after'),
                        help='Capture a standalone contract snapshot without writing proof')
    sync = sub.add_parser('sync-hermes')
    sync.add_argument('project', type=Path)
    sync.add_argument('session')
    recovery = sub.add_parser('recover-hermes', help='Record independently verified local history observations')
    recovery.add_argument('project', type=Path)
    for verb in ('enable', 'work', 'status', 'preview', 'rollback', 'inventory', 'repair-exchanges'):
        parser = sub.add_parser(verb)
        parser.add_argument('project', type=Path)
        if verb == 'work':
            parser.add_argument('--scheduler', action='store_true', help=argparse.SUPPRESS)
        if verb == 'inventory':
            parser.add_argument('--hermes-session', help=argparse.SUPPRESS)
        if verb == 'enable':
            parser.add_argument('--harness', choices=HARNESSES, help='Runner for a new automatic Learning policy')
            parser.add_argument('--model', help='Model for a new automatic Learning policy')
            parser.add_argument('--refresh-profile', action='store_true', help=argparse.SUPPRESS)
            parser.add_argument('--auto-import', action='store_true',
                                help='Forward completed experience from this enrolled Hermes profile')
            linking = parser.add_mutually_exclusive_group()
            linking.add_argument('--preview-linked-roots', action='store_true',
                                 help='Preview new linked skill directories without writing configuration or enrollment')
            linking.add_argument('--approve-linked-root', action='append', default=[], metavar='PATH',
                                 help='Approve an absolute directory from the preview (repeatable)')
            parser.add_argument('--linked-roots-preview-sha256', metavar='DIGEST',
                                help='Match the preview_sha256 returned by --preview-linked-roots')
        if verb == 'rollback':
            parser.add_argument('revision', nargs='?', type=int)
            parser.add_argument('--candidate', help='Undo a staged candidate that has been applied')
            parser.add_argument('--linked', help='Undo an automatically published linked Reflect lesson by ID')
        if verb == 'work':
            parser.add_argument('--lock-fd', type=int, help=argparse.SUPPRESS)
            mode = parser.add_mutually_exclusive_group()
            mode.add_argument('--retry-blocked', action='store_true',
                              help='Queue one validation-only retry for checkpoint-based Learning')
            mode.add_argument('--retry-lesson', metavar='ID',
                              help='Reconsider one unresolved ordinary Reflect lesson by its full ID')
            mode.add_argument('--reflect-topic', help='Review one pending topic without advancing the schedule')
            mode.add_argument('--periodic-review-now', action='store_true',
                              help='Run one periodic review now without changing its deadline')
            mode.add_argument('--home-lesson-origin', type=Path, help=argparse.SUPPRESS)
            mode.add_argument('--home-delivery', action='store_true', help=argparse.SUPPRESS)
            mode.add_argument('--hermes-wake', choices=('approved', 'revoked'), help=argparse.SUPPRESS)
            parser.add_argument('--home-lesson-witness', help=argparse.SUPPRESS)
    for verb in ('curate', 'pin', 'unpin', 'archive', 'restore'):
        parser = sub.add_parser(verb, help='Review or explicitly maintain local SkillCraft skills')
        parser.add_argument('project', type=Path)
        if verb in {'pin', 'unpin', 'archive'}:
            parser.add_argument('skill')
            parser.add_argument('--source', type=Path)
        if verb == 'restore':
            parser.add_argument('archive_id')
    for verb, description in (
        ('stage', 'Save a prepared skill folder as a separate candidate'),
        ('verify-now', 'Run a fresh A/B for a staged candidate without applying it'),
        ('apply', 'Apply a staged candidate by explicit owner request'),
    ):
        parser = sub.add_parser(verb, help=description)
        parser.add_argument('project', type=Path)
        if verb == 'stage':
            parser.add_argument('draft', type=Path)
            parser.add_argument('--source', type=Path, help='Existing source for a revision')
        else:
            parser.add_argument('candidate')
        if verb == 'verify-now':
            parser.add_argument('--evals', type=Path, required=True)
            parser.add_argument('--workspace', type=Path)
            parser.add_argument('--harness', choices=HARNESSES)
            parser.add_argument('--model', required=True)
            parser.add_argument('--judge-model')
            parser.add_argument('--repeats', type=int, default=3)
            parser.add_argument('--timeout', type=int, default=180)
    hermes_import = sub.add_parser('import-hermes', help='Import verified conversations from an enrolled Hermes profile')
    desktop = sub.add_parser('recover-codex', help='Preview missing completed Desktop turns, or save with --save',
                             description=HISTORY_IMPORT_WARNING)
    desktop.add_argument('project', type=Path)
    desktop.add_argument('--transcript', type=Path, required=True, help='Absolute path to a local Desktop rollout')
    desktop.add_argument('--session', required=True)
    desktop.add_argument('--turn', action='append', required=True)
    desktop.add_argument('--save', action='store_true', help='Save the selected eligible text pairs in the journal')
    history = sub.add_parser('import-history', help='Extract lessons from completed local sessions',
                             description=HISTORY_IMPORT_WARNING)
    history.add_argument('project', type=Path)
    history.add_argument('--source', choices=('codex', 'opencode', 'hermes'),
                         help='Native history source, independent of the Learning runtime (default: enrolled Codex)')
    history.add_argument('--profile', type=Path, help='Absolute history profile directory (required for OpenCode and Hermes)')
    history.add_argument('--json', action='store_true', help='Emit the versioned, excerpt-free history result and exit code')
    history.add_argument('--session', action='append', required=True, help='Native session ID; repeat as needed')
    history.add_argument('--turn', action='append', default=[], help='Selected completed native turn ID; repeat as needed')
    history_mode = history.add_mutually_exclusive_group()
    history_mode.add_argument('--preview', action='store_true', help='Show the import counts without saving observations')
    history_mode.add_argument('--run', action='store_true', help='Evaluate only the selected imported work through Reflect')
    history_mode.add_argument('--reflect-repeated', action='store_true',
                              help='Compare 2–12 selected turns and queue supported lessons for Learning')
    hermes_import.add_argument('project', type=Path)
    hermes_import.add_argument('--from-profile', type=Path, required=True, help='Hermes profile home directory')
    periodic_turn = sub.add_parser('periodic-turn', help=argparse.SUPPRESS)
    periodic_turn.add_argument('project', type=Path)
    periodic_turn.add_argument('session')
    periodic_turn.add_argument('turn')
    ingest = sub.add_parser('ingest', help='Import a completed A/B or an explicit feedback file')
    ingest.add_argument('workspace', type=Path)
    ingest.add_argument('--project', type=Path)
    ingest.add_argument('--feedback', type=Path)
    ingest.add_argument('--selection', type=Path, help='Grading selection used for the reviewed report')
    args = cli.parse_args(argv)
    try:
        home = args.hermes_home
        if args.command == 'work' and args.hermes_wake and home is None:
            raise ValueError('A Hermes wake requires a profile worker')
        journal_id = tuple(args.hermes_journal) if args.hermes_journal else None
        if (journal_id or args.hermes_origin) and (home is None or args.command not in ('work', 'idle-timer')):
            raise ValueError('A journal identity requires a Hermes worker or timer handoff')
        if home is not None:
            journal_commands = {'enable', 'confirm-project', 'inventory', 'native-inventory', 'observe', 'status',
                                'preview', 'sync-hermes', 'recover-hermes', 'periodic-turn', 'work', 'idle-timer'}
            if not home.is_absolute() or args.command not in journal_commands:
                raise ValueError('This command requires an absolute Hermes profile path and a supported journal operation')
        if args.command == 'confirm-project':
            from scripts.learning_scheduler_registry import confirm_project

            print(json.dumps(confirm_project(args.project, home), ensure_ascii=False))
            return 0
        if args.command == 'scheduler-tick':
            from scripts.learning_scheduler import tick
            launched = os.environ.pop('SKILLCRAFT_SCHEDULED_ENTRY', None) == __file__
            report = tick(dry_run=args.dry_run)
            if not args.dry_run and launched:
                from scripts.learning_agent_lifecycle import after_tick
                after_tick(report)
            print(json.dumps(report, ensure_ascii=False))
            return 0
        if args.command == 'scheduler-watch':
            from scripts.learning_scheduler import watch
            watch(args.descriptor)
            return 0
        if args.command == 'scheduler-agent':
            from scripts.learning_launchagent import manage
            print(json.dumps(manage(args.action), ensure_ascii=False))
            return 0
        if args.command == 'idle-timer':
            from scripts.learning_scheduler import serve
            if args.renewal and not journal_id:
                raise ValueError('A timer renewal requires its Hermes journal')
            if home is not None and not args.hermes_origin:
                # An older launcher could not identify the original directories.
                os.close(args.descriptor)
                return 0
            serve(args.project, home, args.descriptor, journal_id=journal_id, renewal=args.renewal,
                  origin=args.hermes_origin)
            return 0
        if args.command == 'work' and args.home_delivery:
            from scripts.learning_home import deliver_home

            if home is not None or not args.scheduler or args.home_lesson_witness is not None:
                raise ValueError('Home delivery requires a scheduled shared project worker')
            config = config_for(args.project)
            if not config or config['scope'] != 'project' or config['root'] != args.project.resolve():
                raise ValueError('Home delivery requires the enrolled project root')
            _run_worker(args, None, deliver_home, config, worker_config=config, lock_fd=args.lock_fd)
            return 0
        if args.command == 'work' and home is not None:
            if (args.lock_fd is None or args.retry_blocked or args.reflect_topic is not None
                    or args.periodic_review_now or args.retry_lesson is not None):
                raise ValueError('Profile task work requires the inherited Hermes hook lock')
            from scripts.learning_profile import inherited_worker
            from scripts.learning_worker import work_profile

            selected = inherited_worker(args.project, home, args.lock_fd, args.hermes_origin, journal_id)
            # Older commands cannot distinguish withdrawal from an approved resume.
            if not selected or not args.hermes_wake or (args.scheduler and args.hermes_wake == 'revoked'):
                os.close(args.lock_fd)
                return 0
            if args.hermes_wake == 'revoked':
                work_profile(args.project, home, args.lock_fd, selected=selected, revoked_only=True)
            else:
                _run_worker(args, home, work_profile, args.project, home, args.lock_fd, selected=selected)
            return 0
        if args.command == 'observe':
            payload = json.load(sys.stdin)
            protocol = os.environ.get('SKILLCRAFT_CAPTURE_RECEIPT')
            receipt = protocol in ('1', '2')
            if protocol == '2' and payload.get('event') == 'request_route':
                from scripts.learning_priority import observe_route

                print(json.dumps({'updated': observe_route(payload, home)}))
                return 0
            if protocol == '2' and 'opencode_cursor' in payload:
                from scripts.learning_journal import cursor

                if home is None and set(payload) == {'project', 'opencode_cursor'}:
                    print(json.dumps(cursor(payload['project'], payload['opencode_cursor'])))
                return 0
            if 'desktop_reconcile' in payload:
                from scripts.learning_desktop import reconcile

                if home is None and receipt and set(payload) == {'project', 'desktop_reconcile'}:
                    print(json.dumps(reconcile(payload['project'], payload['desktop_reconcile'])))
                return 0
            if 'desktop_stop' in payload:
                from scripts.learning_desktop import recover_stop

                if home is None and set(payload) == {'project', 'desktop_stop'}:
                    details = {}
                    recovered = recover_stop(payload['project'], payload['desktop_stop'], details=details)
                    if receipt:
                        print(json.dumps({'status': 'recovered' if recovered else 'skipped', **details}))
                return 0
            if 'goal_stop' in payload:
                # Check the owner before the same process offers its answer
                # to ordinary review. The binding is verified from the rollout.
                from scripts.learning_desktop import reconcile

                event = payload.pop('goal_stop')
                if (home is not None or protocol != '2' or payload.get('harness') != 'codex'
                        or payload.get('role') != 'assistant' or not isinstance(event, dict)
                        or event.get('hook_event_name') != 'Stop' or event.get('turn_id') != payload.get('turn')
                        or event.get('session_id') != payload.get('session')):
                    return 1
                reconcile(payload['project'], event)
            artifact_snapshot = payload.pop('artifact_snapshot', True) is True
            result = {} if protocol == '2' else None
            from scripts.learning_scheduler_registry import InspectionStopped

            try:
                inserted = observe(**payload, hermes_home=home, artifact_snapshot=artifact_snapshot,
                                   arm_on_completion=True, receipt=result)
            except InspectionStopped:
                return 1
            if home is not None or receipt:
                print(json.dumps({'inserted': inserted, **(result or {})}))
            return 0
        if args.command == 'native-inventory':
            if home is None:
                from scripts.learning_experience_publish import wake_recovery

                wake_recovery(args.project)
            else:
                from scripts.learning_profile import wake_profile

                wake_profile(args.project, home, recovery_only=True)
            print(json.dumps(native_inventory(args.project, args.harness, args.model,
                                              include_home=args.include_home, codex_home=args.codex_home,
                                              hermes_home=home, hermes_session=args.hermes_session),
                             ensure_ascii=False))
            return 0
        if args.command == 'verify-artifact':
            print(json.dumps(verify_artifact(args.project, args.harness, args.session, args.turn,
                                             topic=args.topic, case_id=args.case_id, inspect=args.inspect),
                             ensure_ascii=False))
            return 0
        if args.command == 'import-hermes':
            print(json.dumps(import_hermes(args.project, args.from_profile)))
            return 0
        if args.command == 'recover-codex':
            from scripts.learning_recover_codex import recover
            if args.save:
                print(f'Warning: {HISTORY_IMPORT_WARNING}', file=sys.stderr, flush=True)
            print(json.dumps(recover(args.project, args.transcript, args.session, args.turn, save=args.save)))
            return 0
        if args.command == 'import-history':
            from scripts.learning_history import import_history

            if not args.preview:
                print(f'Warning: {HISTORY_IMPORT_WARNING}', file=sys.stderr, flush=True)
            result = import_history(args.project, args.session, turn_ids=args.turn,
                                    source=args.source, profile=args.profile, preview=args.preview,
                                    run=args.run, reflect_repeated=args.reflect_repeated)
            code = 0
            if args.json:
                from scripts.history_report import machine_report

                result, code = machine_report(args, result)
            print(json.dumps(result, ensure_ascii=False))
            return code
        if args.command == 'sync-hermes':
            if home is None or not args.session:
                raise ValueError('Hermes synchronization requires a profile and a session')
            print(json.dumps(import_hermes(args.project, home, completed_session=args.session, automatic=True)))
            return 0
        if args.command == 'recover-hermes':
            if home is None:
                raise ValueError('Recovery requires the Hermes profile that owns the session')
            payload = json.load(sys.stdin)
            print(json.dumps(recover_hermes(args.project, home, session=payload['session'], items=payload['items'])))
            return 0
        if args.command == 'ingest':
            if args.selection and not args.feedback:
                raise ValueError('--selection requires --feedback')
            result = (ingest_feedback(args.workspace, args.feedback, project=args.project, selection=args.selection)
                      if args.feedback else {'new_evidence': notify_eval(args.workspace, project=args.project)})
            print(json.dumps(result))
            return 0
        if args.command == 'enable':
            result = enable_learning(args, home)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'periodic-turn':
            if home is None:
                raise ValueError('Periodic Hermes dispatch requires its profile')
            from scripts.learning_automation import permits

            config = config_for(args.project)
            local = config_for(args.project, hermes_home=home)
            if (not config or not local or home != home.resolve()
                    or config['root'] != args.project.resolve() or local['root'] != config['root']
                    or local['fingerprint'] != config['fingerprint'] or not local['auto_import']
                    or config.get('automation_needs_approval') or 'sessions' not in config['sources']
                    or 'sessions' not in local['sources']
                    or not permits(config, 'background') or not permits(local, 'background')
                    or (config.get('automation') or {}).get('periodic_review') is None):
                print(json.dumps({'scheduled': False}))
                return 0
            from scripts.learning_periodic_schedule import enqueue_completed_turn
            with connection(config) as db:
                scheduled = enqueue_completed_turn(db, config, 'hermes', args.session, args.turn)
            if scheduled:
                wake(config)
            print(json.dumps({'scheduled': scheduled}))
            return 0
        hermes_approvals = (hermes_approval_status(args.project, home)
                            if home is not None and args.command == 'status' else None)
        if home is None and args.command == 'inventory':
            from scripts.learning_experience_publish import wake_recovery

            wake_recovery(args.project)
        try:
            config = config_for(args.project, hermes_home=home)
        except (OSError, ValueError):
            if home is None and args.command == 'work':
                from scripts.learning_worker import recover_revoked_scope

                recover_revoked_scope(args.project, args.lock_fd)
            raise
        if args.command == 'rollback' and sum(
                value is not None for value in (args.revision, args.candidate, args.linked)) != 1:
            raise ValueError('Choose a numeric revision, --candidate ID or --linked ID')
        if args.command in {'stage', 'verify-now', 'apply'} or (args.command == 'rollback' and args.candidate):
            print(json.dumps(candidate_action(args, config or candidate_config(args.project)), ensure_ascii=False))
            return 0
        if home is None and args.command == 'work':
            from scripts.learning_worker import recover_revoked_scope

            recovered = recover_revoked_scope(args.project, args.lock_fd, current_root=config['root'] if config else None)
            if recovered:
                print(json.dumps({'status': 'approval_changed', 'rolled_back': recovered}))
                return 0
            if args.lock_fd is not None and config and config['root'] != args.project.resolve():
                # The wake command holds only the originally scheduled scope's lock.
                return 0
        if not config:
            if hermes_approvals is not None:
                print(json.dumps({'approvals': hermes_approvals}, ensure_ascii=False))
                return 0
            if home is None and args.command in {'status', 'preview'}:
                candidates = staged_candidates(candidate_config(args.project)['state'])
                if candidates:
                    print(json.dumps({'candidates': candidates}, ensure_ascii=False))
                    return 0
            if args.command == 'status' and args.project.resolve() == Path.home().resolve():
                raise ValueError('Home Learning is unavailable or disabled (policy_unavailable_or_disabled). '
                                 'Check the Home policy and approval before enabling background work.')
            raise ValueError('Project learning is not enabled')
        if home is not None and 'sessions' not in config['sources'] and args.command not in {'status', 'preview'}:
            raise ValueError('Hermes requires sessions in the learning sources')
        if args.command in {'curate', 'pin', 'unpin', 'archive', 'restore'}:
            from scripts.learning_curator import dispatch
            if args.project.resolve() != config['root']:
                raise ValueError('Run Curator from the enrolled scope root')
            source = getattr(args, 'source', None)
            if source is not None:
                source = source.expanduser()
                if source.is_absolute():
                    source = source.relative_to(config['root'])
                source = source.as_posix()
            result = dispatch('report' if args.command == 'curate' else args.command,
                              root=config['root'], state_dir=config['state'],
                              skill=getattr(args, 'skill', None), source=source,
                              archive_id=getattr(args, 'archive_id', None))
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'inventory':
            versions = source_inventory(config, hermes=home is not None)
            print(json.dumps({'root': str(config['root']), 'versions': versions,
                              'auto_import': config['auto_import'],
                              **_hermes_view_inventory(config, home, args.hermes_session)} if home else versions,
                             ensure_ascii=False))
        elif args.command == 'work':
            from scripts.learning_worker import work
            from scripts.learning_home import process_task_lessons, wake_task_destination

            if config.get('learning_permissions', {}).get('background') is False:
                raise ValueError('Background Learning is disabled by the owner')
            if args.home_lesson_witness is not None and args.home_lesson_origin is None:
                raise ValueError('A Home lesson witness needs its exact origin scope')
            if args.home_lesson_origin is not None:
                if home is not None or config['scope'] != 'home' or config['root'] != args.project.resolve():
                    raise ValueError('Only the enrolled Home worker may review routed project rules')
                report = process_task_lessons(config, args.home_lesson_origin.resolve(), lock_fd=args.lock_fd,
                                              witness=args.home_lesson_witness, scheduled=args.scheduler)
                print(json.dumps(report, ensure_ascii=False))
                return 0
            if args.retry_blocked:
                if config.get('automation') is not None or config.get('automation_needs_approval'):
                    raise ValueError('--retry-blocked requires checkpoint-based Learning. '
                                     'For scheduled Learning, use work without this flag to check or resume the batch.')
                with connection(config) as db:
                    queue(db, f'manual-retry:{secrets.token_hex(16)}')
            if args.retry_lesson is not None and args.lock_fd is not None:
                raise ValueError('Retry one lesson directly without a hook lock')
            report = _run_worker(args, home, work, config, worker_config=config,
                          lock_fd=args.lock_fd, reflect_topic=args.reflect_topic,
                          **({'retry_lesson': args.retry_lesson} if args.retry_lesson is not None else {}),
                          periodic_review_now=args.periodic_review_now,
                          retry_blocked=args.retry_blocked)
            if report is _SCHEDULED_DEFERRED:
                return 0
            if config['scope'] == 'project':
                if args.lock_fd is not None:
                    from scripts.learning_scheduler import launch_approved
                    if not launch_approved(config, scheduled=False):
                        return 0
                if args.retry_lesson is None:
                    wake_task_destination(config)
                elif report:
                    for item in report.get('items', []):
                        outcome = item.get('result') or {}
                        witness = (outcome.get('candidate') or {}).get('home_witness')
                        if outcome.get('status') == 'routed_to_home' and witness:
                            wake_task_destination(config, witness=witness)
            if report is not None and args.lock_fd is None:
                print(json.dumps(report, ensure_ascii=False))
        elif args.command == 'repair-exchanges':
            from scripts.learning_worker import repair_legacy_exchanges
            print(json.dumps(repair_legacy_exchanges(config), ensure_ascii=False))
        elif args.command == 'rollback':
            if args.linked:
                from scripts.learning_linked_publication import rollback_reflect

                print(json.dumps(rollback_reflect(config, args.linked), ensure_ascii=False))
            else:
                from scripts.learning_worker import rollback_revision
                print(json.dumps(rollback_revision(config, args.revision), ensure_ascii=False))
        else:
            with connection(config) as db:
                summary = {
                    'scope': config['scope'],
                    'selection': config['selection'],
                    'skills': sorted(config['skills']),
                    'approved_skills': sorted(name for name, _ in approved_skill_sources(config)),
                    'messages': db.execute('SELECT COUNT(*) FROM messages').fetchone()[0],
                    'model_steps': db.execute('SELECT COALESCE(SUM(steps),0) FROM model_steps').fetchone()[0],
                    **({'auto_import': config['auto_import']} if home is not None else {}),
                    'evidence': {r[0]: r[1] for r in db.execute('SELECT kind,COUNT(*) FROM evidence GROUP BY kind')},
                    'baseline_feedback': db.execute('SELECT COUNT(*) FROM baseline_feedback').fetchone()[0],
                    'checkpoints': {r[0]: r[1] for r in db.execute('SELECT status,COUNT(*) FROM checkpoints GROUP BY status')},
                    'revisions': [dict(r) for r in db.execute('SELECT * FROM revisions ORDER BY id DESC LIMIT 20')],
                }
                if hermes_approvals is not None:
                    summary['approvals'] = hermes_approvals
                if config.get('managed_defaults'):
                    from scripts.learning_defaults import PREFERENCES

                    rules = config['automation']
                    summary['managed_defaults'] = {
                        'preferences': str(Path.home() / PREFERENCES),
                        'ab_before_apply': rules['ab_before_apply'],
                        'auto_apply': rules['auto_apply'],
                        'models': {harness: profile['model'] for harness, profile in rules['harnesses'].items()},
                        'status': 'ready' if rules['harnesses'] else 'waiting_for_native_model',
                        'cost': 'Reflect and review can use model quota. A/B adds separate model calls.',
                    }
                assessment = None
                if args.command == 'status':
                    from scripts import learning_journal_schema

                    if learning_journal_schema.enabled(config) and learning_journal_schema.installed(db):
                        assessment = config
                records = (staged_candidates(config['state'], limit=None, assessment=assessment)
                           if home is None or args.command == 'status' else [])
                if args.command == 'status':
                    from scripts.learning_journal import status as turn_status
                    from scripts.learning_outcomes import current_assessment
                    from scripts.learning_timing_store import status as timing_status

                    summary['turn_capture'] = turn_status(db, config)
                    summary['request_timing'] = timing_status(db)
                    summary['current_assessment'] = current_assessment(db, config, candidates=records)
                    for record in records:
                        record.pop('publication_comparison', None)
                        record.pop('publication_ms', None)
                if config.get('activity_v1') is not None:
                    summary['activity'] = activity_status(db)
                if config['scope'] == 'project':
                    from scripts.learning_home import route_status

                    summary['home_lessons'] = route_status(db)
                periodic_config = config_for(args.project) if config.get('hermes') else config
                if ((periodic_config or {}).get('automation') or {}).get('periodic_review') is not None:
                    from scripts.learning_periodic_schedule import status as periodic_status
                    if periodic_config is config:
                        summary['periodic_review'] = periodic_status(db, config)
                    else:
                        with connection(periodic_config) as periodic_db:
                            summary['periodic_review'] = periodic_status(periodic_db, periodic_config)
                if config.get('automation_needs_approval'):
                    summary['automation'] = AUTOMATION_APPROVAL_REQUIRED.copy()
                elif config.get('automation') is not None and home is None:
                    from scripts.learning_batch import batch_status
                    summary['automation'] = batch_status(config, db)
                    if config['automation'].get('reflect'):
                        from scripts.learning_reflection import lesson_view
                        summary['lessons'] = lesson_view(config, db)
                        from scripts.learning_outcomes import status as outcome_status
                        from scripts.learning_automation import CONTINUOUS_DEFAULTS, options
                        summary['outcomes'] = outcome_status(db, config)
                        summary['automation']['settings'] = {
                            key: options(config['automation'], key) for key in CONTINUOUS_DEFAULTS
                        }
            if home is None:
                if args.command == 'status':
                    from scripts.learning_desktop import diagnostics as codex_diagnostics

                    capture_diagnostics = codex_diagnostics(config['root'])
                    if capture_diagnostics:
                        summary['codex_capture'] = {'recent': capture_diagnostics}
                summary['candidates'] = records[:20]
                publication_states = {'applied_checked', 'applied_verified', 'applied_manual',
                                      'applied_manual_unverified', 'rolled_back'}
                summary['publications'] = [record for record in records if record['status'] in publication_states][:20]
            view = learning_view(config)
            summary.update(evidence_groups=view['groups'], history=view['history'], next_actions=view['preview'])
            if args.command == 'preview':
                preview = {'skills': view['preview'], 'evidence_groups': view['groups']}
                if 'automation' in summary:
                    preview['automation'] = summary['automation']
                if 'candidates' in summary:
                    preview['candidates'] = summary['candidates']
                if 'lessons' in summary:
                    preview['lessons'] = summary['lessons']
                if 'home_lessons' in summary:
                    preview['home_lessons'] = summary['home_lessons']
                print(json.dumps(preview, ensure_ascii=False))
            else:
                from scripts.learning_automation import permission_status
                from scripts.learning_scheduler import status as scheduler_status
                summary['permissions'] = permission_status(config)
                scope = {**config, 'task_profile': home} if home is not None else config
                summary['scheduler'] = scheduler_status(scope)
                print(json.dumps(summary, ensure_ascii=False))
        return 0
    except (OSError, TypeError, ValueError, KeyError, RuntimeError, sqlite3.Error) as error:
        if args.command == 'import-history' and args.json:
            from scripts.history_report import error_report
            from scripts.history_sources import HistoryRejected

            rejected = isinstance(error, ValueError)
            reason = 'selection_or_policy_rejected' if rejected else 'import_failed'
            if isinstance(error, HistoryRejected):
                reason = error.reason
            print(json.dumps(error_report(args.source or 'codex', reason)))
            return 2 if rejected else 1
        if args.command != 'observe':
            print(str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
