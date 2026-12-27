"""Owner-activated defaults for new Learning scopes.

Native adapters enroll a scope. Readers and workers only load an existing
record. An authored policy continues to use its explicit approval path.
"""

from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import re
import stat

# The native hook can resolve a directory before selecting the worker Python.
PROJECT_MARKERS = ('.git', '.hg', '.svn', 'AGENTS.md')
DEFAULT_MAX_CANDIDATES_PER_BATCH = 10
# Used only to reproduce v1 policy fingerprints for existing journals.
V1_MAX_CANDIDATES_PER_BATCH = 3

RECORD = 'defaults-v1.json'
PREFERENCES = Path('.config/skillcraft/learning-defaults.json')
MODEL_NAME = re.compile(r'[A-Za-z0-9._:/#-]{1,160}\Z')


def candidate_limit(automation):
    return automation.get('max_candidates_per_batch', DEFAULT_MAX_CANDIDATES_PER_BATCH)


def native_root(project):
    path = Path(project).resolve(strict=True)
    home = Path.home().resolve()
    if not path.is_dir():
        raise ValueError('Learning requires an existing workspace directory')
    if path == home:
        return path
    fallback = None
    for parent in (path, *path.parents):
        if parent == home or parent.parent == parent:
            break
        if fallback is None and (parent / 'AGENTS.md').is_file():
            fallback = parent
        if any((parent / marker).exists() or (parent / marker).is_symlink()
               for marker in PROJECT_MARKERS if marker != 'AGENTS.md'):
            return parent
        if parent.is_mount():
            break
    return fallback or path


def _owner_file(path, *, owner_root=None):
    base = owner_root or Path.home().resolve()
    return _owner_snapshot(base, path.relative_to(base))


def _owner_snapshot(base, relative):
    """Walk the owner directories once per read, even for the fixed preferences path."""
    from scripts.learning import read_regular

    if relative.anchor or '..' in relative.parts:
        raise ValueError('Expected settings relative to the owner directory')
    path = base
    for part in relative.parts:
        parent = path
        path = parent / part
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise ValueError('Default Learning state cannot use a symbolic link')
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('Default Learning settings must be controlled by the local user')
    snapshot = read_regular(path)
    if snapshot is not None:
        info = path.stat(follow_symlinks=False)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('Default Learning settings must be controlled by the local user')
    return snapshot


def preferences():
    from scripts.utils import safe_id

    home = Path.home().resolve()
    snapshot = _owner_snapshot(home, PREFERENCES)
    if snapshot is None:
        return {}
    value = json.loads(snapshot[0])
    if not isinstance(value, dict) or set(value) - {
            'enabled', 'exclude', 'ab_before_apply', 'linked_skill_roots', 'continuous_learning', 'periodic_review',
            'permissions', 'skills'}:
        raise ValueError('Unsupported default Learning preferences')
    from scripts.learning_automation import permission_settings
    permission_settings(value.get('permissions', {}))
    if any(type(value[key]) is not bool for key in ('enabled', 'ab_before_apply', 'continuous_learning') if key in value):
        raise ValueError('Default Learning preferences must use boolean flags')
    review = value.get('periodic_review', {})
    if (not isinstance(review, dict) or review.keys() - {'enabled', 'include_existing'}
            or any(type(flag) is not bool for flag in review.values())):
        raise ValueError('Default periodic_review accepts only boolean enabled and include_existing flags')
    excluded = value.get('exclude', [])
    if not isinstance(excluded, list) or any(not isinstance(name, str) or name != safe_id(name) for name in excluded):
        raise ValueError('Default Learning exclude must contain exact skill IDs')
    from scripts.learning import archive_protection, configured_linked_roots

    skills = value.get('skills', {})
    if not isinstance(skills, dict):
        raise ValueError('Default Learning skills must be a settings object')
    for name, settings in skills.items():
        if name != safe_id(name) or not isinstance(settings, dict) or settings.keys() - {'protect_from_archive'}:
            raise ValueError('Default Learning skills must map exact skill IDs to archive protection settings')
        archive_protection(settings)
    configured_linked_roots(value, 'all')
    return value


def _native_model(harness, model):
    from scripts.harness import HARNESSES, model_ref

    if harness not in HARNESSES:
        raise ValueError('Unsupported default Learning harness')
    if not isinstance(model, str) or not MODEL_NAME.fullmatch(model):
        raise ValueError('Invalid native Learning model')
    model_ref(model, harness)
    return model


def default_snapshot(root, *, hermes_home=None):
    from scripts.learning import learning_state
    from scripts.learning_automation import default_automation
    from scripts.learning_editable import DEFAULT_EDITABLE

    state = learning_state(root)
    snapshot = _owner_file(state / RECORD)
    if snapshot is None:
        return None
    record = json.loads(snapshot[0])
    if (not isinstance(record, dict) or set(record) - {'root', 'models', 'codex_profile', 'hermes_profile',
                                                   'continuous_v1', 'continuous_mutations_v1'}
            or record['root'] != str(root) or not isinstance(record['models'], dict)):
        raise ValueError('Invalid default Learning enrollment')
    models = {harness: {'model': _native_model(harness, model)}
              for harness, model in record['models'].items()}
    codex_profile = record.get('codex_profile')
    if codex_profile is not None:
        if (not isinstance(codex_profile, str) or not Path(codex_profile).is_absolute()
                or Path(codex_profile).resolve() != Path(codex_profile)):
            raise ValueError('Invalid Codex profile in default Learning enrollment')
        if 'codex' in models:
            models['codex']['codex_home'] = codex_profile
    profile = record.get('hermes_profile')
    if hermes_home is not None:
        active = hermes_home.resolve()
        if (profile != str(active)
                or _owner_file(learning_state(root, active) / 'enabled', owner_root=active) is not None):
            return None
    if profile is not None:
        profile_path = Path(profile)
        if not profile_path.is_absolute() or profile_path.resolve() != profile_path:
            raise ValueError('Invalid Hermes profile in default Learning enrollment')
        if 'hermes' in models:
            models['hermes']['home'] = profile
    options = preferences()
    raw = {
        'schema_version': 1, 'enabled': options.get('enabled', True),
        'scope': 'home' if root == Path.home().resolve() else 'project',
        'sources': ['sessions', 'evals'], 'selection': 'all',
        'exclude': options.get('exclude', []), 'defaults': {'editable': list(DEFAULT_EDITABLE)},
        'linked_skill_roots': options.get('linked_skill_roots', []),
        'automation': default_automation(models),
    }
    if profile is not None:
        raw['_managed_hermes_profile'] = profile
    # Keep the managed v1 policy identity stable for existing journal receipts.
    from scripts.learning_automation import CONTINUOUS_DEFAULTS

    for key in CONTINUOUS_DEFAULTS:
        raw['automation'].pop(key, None)
    # Pausing an existing grant must preserve the identity of ordinary Reflect
    # evidence, including manual retries. config_for applies the live switch.
    if record.get('continuous_v1') is True or options.get('continuous_learning') is True:
        raw['_continuous_v1'] = True
        if record.get('continuous_mutations_v1') is True:
            raw['_continuous_mutations_v1'] = True
    raw['automation']['interval_days'] = 7
    raw['automation']['max_candidates_per_batch'] = V1_MAX_CANDIDATES_PER_BATCH
    raw['automation']['ab_before_apply'] = options.get('ab_before_apply', False)
    if 'permissions' in options:
        raw['automation']['permissions'] = options['permissions']
    raw['automation']['periodic_review'] = {'mode': 'improve'}
    return (json.dumps(raw, ensure_ascii=False, sort_keys=True).encode(), 0o600)


def matches_home_profile(root, codex_home, hermes_home):
    """The managed enrollment can bind a profile before recording its first model."""
    from scripts.learning import learning_state

    if codex_home is None and hermes_home is None:
        return True
    marker = _owner_file(learning_state(root) / RECORD)
    record = json.loads(marker[0]) if marker else None
    return (isinstance(record, dict) and record.get('root') == str(root)
            and (codex_home is None or record.get('codex_profile') == str(codex_home.resolve()))
            and (hermes_home is None or record.get('hermes_profile') == str(hermes_home.resolve())))


def _authored_root(path):
    from scripts.learning import read_learning_config

    home = Path.home().resolve()
    for root in (path, *path.parents):
        if root == home and path != home:
            break
        if read_learning_config(root) is not None:
            return root
    return None


@contextmanager
def _enrollment_lock(state):
    import fcntl

    with os.fdopen(os.open(state / 'defaults.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
                          0o600), 'w') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def enroll_native_scope(project, harness, model=None, *, codex_home=None, hermes_home=None):
    from scripts.harness import HARNESSES
    from scripts.learning import INTERNAL, enrollment_lock, learning_state, write_enrollment
    from scripts.learning_scheduler_registry import bind_project, project_identity

    path = Path(project).resolve(strict=True)
    if os.environ.get(INTERNAL) == '1':
        return path
    authored = _authored_root(path)
    if authored is not None:
        return authored
    root = native_root(path)
    stat = root.stat()
    if stat.st_uid != os.getuid() or stat.st_mode & 0o022 or root.parent == root:
        raise ValueError('Default Learning requires a workspace controlled by the local user')
    if harness not in HARNESSES:
        raise ValueError('Unsupported default Learning harness')
    if (harness == 'hermes') != (hermes_home is not None):
        raise ValueError('Native Hermes Learning requires its active profile')
    if codex_home is not None:
        if harness != 'codex' or not codex_home.is_absolute():
            raise ValueError('Native Codex Learning requires an absolute profile path')
        codex_home = codex_home.resolve(strict=True)
        info = codex_home.stat()
        if not codex_home.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('Default Learning requires a Codex profile controlled by the local user')
    if hermes_home is not None:
        hermes_home = hermes_home.resolve(strict=True)
        if (_owner_file(learning_state(root, hermes_home) / 'enabled', owner_root=hermes_home) is not None
                or not hermes_home.is_dir()):
            return root
    if model is not None:
        model = _native_model(harness, model)
    state = learning_state(root)
    selected = learning_state(root, hermes_home)
    project_id = project_identity(root, state=selected)
    marker = state / RECORD
    previous = _owner_file(marker)  # Validate the state path before creating directories.
    owner_options = preferences()
    if owner_options.get('enabled') is False:
        return root
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    initial = enrollment_lock(root, initial=True) if previous is None else nullcontext()
    with initial, _enrollment_lock(state):
        authored = _authored_root(path)
        if authored is not None:
            return authored
        snapshot = _owner_file(marker)
        if snapshot is None:
            for name in ('enabled', 'journal.sqlite'):
                prior = state / name
                if prior.exists() or prior.is_symlink():
                    return root
        if snapshot is None:
            record = {'root': str(root), 'models': {}, 'continuous_v1': True}
            if owner_options.get('continuous_learning', True):
                record['continuous_mutations_v1'] = True
        else:
            default_snapshot(root)  # Reject corrupt records before updating them.
            record = json.loads(snapshot[0])
        if codex_home is not None:
            if record.get('codex_profile', str(codex_home)) != str(codex_home):
                return root
            record['codex_profile'] = str(codex_home)
        if hermes_home is not None:
            if record.get('hermes_profile', str(hermes_home)) != str(hermes_home):
                return root
            record['hermes_profile'] = str(hermes_home)
        if model is not None and harness not in record['models']:
            record['models'][harness] = model
        contents = (json.dumps(record, sort_keys=True) + '\n').encode()
        if snapshot is None or contents != snapshot[0]:
            def verify():
                current_options = preferences()
                if (_authored_root(path) is not None or current_options.get('enabled') is False
                        or (snapshot is None and current_options.get('continuous_learning', True)
                            != owner_options.get('continuous_learning', True))):
                    raise ValueError('Default Learning policy changed during enrollment')
            bind_project(root, state, project_id)
            if selected != state:
                bind_project(root, selected, project_id)
            write_enrollment([(marker, snapshot, contents)], verify)
            from scripts.learning import register_enrollment

            register_enrollment(root, None, {'enabled': str(root)})
    return root
