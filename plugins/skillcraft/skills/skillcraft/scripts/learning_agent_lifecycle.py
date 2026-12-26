"""Per-user macOS scheduler consent, maintenance and user-visible recovery."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

if __name__ == '__main__':
    if len(sys.argv) != 2 or not sys.flags.isolated or not sys.flags.no_site:
        raise SystemExit('Expected an isolated SkillCraft plugin launch')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import learning_launchagent as agent, python_runtime


def _retry_with_supported_python():
    """A stale SkillCraft venv can precede a supported Homebrew interpreter."""
    for candidate in ('/opt/homebrew/bin/python3', '/usr/local/bin/python3'):
        try:
            python = str(agent._checked_python(candidate))
            flags = [python, '-I', '-S', '-B']
            probe = subprocess.run(
                [*flags, str(Path(python_runtime.__file__).resolve())],
                cwd='/', stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=3,
            )
            if probe.returncode == 0:
                os.execv(python, [*flags, str(Path(__file__).resolve()), sys.argv[1]])
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
    raise SystemExit(python_runtime.requirement(sys.version_info))


if __name__ == '__main__' and not python_runtime.supported(sys.version_info):
    _retry_with_supported_python()


STATE = Path('Library/Application Support/SkillCraft/Scheduler')
RECEIPT = 'installation.json'
ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)
OFFER = (
    'Enable autonomous Learning on this Mac? SkillCraft will install one login agent for all clients, '
    'check for work every minute and refresh its copy on plugin updates. Existing permissions still '
    'apply, including model use and publication. Standard mode uses the built-in timer.'
)
UNINSTALL = (
    'No registered SkillCraft installation remains. Remove the SkillCraft login agent? '
    'Learning journals and previously created skills will be kept.'
)
FAILURE = (
    'The SkillCraft LaunchAgent is unavailable. Learning will use the built-in timer. '
    'Check scheduler-agent status or run scheduler-agent install from a trusted copy to repair it.'
)
ACTIVATE_CODEX = (
    'A newer SkillCraft package is waiting. Review the updated Codex hooks and start a fresh '
    'Codex session, then check scheduler-agent status.'
)
REFRESH_FAILED = (
    'SkillCraft could not refresh the LaunchAgent. The previous verified copy is still active. '
    'Run scheduler-agent install from the updated trusted plugin to retry.'
)


def _personal(home):
    return (sys.platform == 'darwin' and os.environ.get('HOME') == str(home)
            and Path.home() == home and home.resolve() == home)


def _dialog(message, primary, alternative):
    # All arguments are constants. Neither a client event nor model output can answer.
    script = (
        'on run argv\n'
        'try\n'
        'set answer to display dialog (item 1 of argv) with title "SkillCraft" '
        'buttons {item 2 of argv, item 3 of argv} default button 1 cancel button 1 giving up after 120\n'
        'if gave up of answer then return "standard"\n'
        'if button returned of answer is (item 3 of argv) then return "confirmed"\n'
        'return "standard"\n'
        'on error number -128\nreturn "standard"\nend try\nend run'
    )
    result = subprocess.run(
        ['/usr/bin/osascript', '-e', script, message, alternative, primary],
        cwd='/', env={}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=130, check=True,
    )
    return result.stdout.strip() == 'confirmed'


def _notify(message):
    script = 'on run argv\ndisplay notification (item 1 of argv) with title "SkillCraft"\nend run'
    subprocess.run(['/usr/bin/osascript', '-e', script, message], cwd='/', env={}, timeout=10,
                   stdin=subprocess.DEVNULL, capture_output=True, check=True)


def _atomic(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _read(state):
    try:
        agent._directory(state, private=True)
        with agent._file(state / RECEIPT, private=True) as stream:
            record = json.load(stream)
    except FileNotFoundError:
        return {'schema': 1, 'mode': 'new', 'installs': {}}
    if (not isinstance(record, dict) or record.get('schema') != 1
            or record.get('mode') not in ('new', 'standard', 'autonomous')
            or not isinstance(record.get('installs'), dict) or not isinstance(record.get('origins', {}), dict)):
        raise ValueError('Invalid SkillCraft scheduler installation record')
    if ('runtime' in record and (not isinstance(record['runtime'], str)
                                or not agent.RUNTIME.fullmatch(record['runtime'])
                                or record.get('current') not in record['installs'])):
        raise ValueError('Invalid scheduler runtime identity')
    for key, entry in record['installs'].items():
        if (not Path(key).is_absolute() or '..' in Path(key).parts or not isinstance(entry, dict)
                or entry.get('client') not in ('codex', 'hermes', 'opencode', 'manual')):
            raise ValueError('Invalid SkillCraft scheduler installation identity')
    for entry in (record, *record['installs'].values()):
        version = entry.get('version')
        if version is not None and (not isinstance(version, list) or len(version) != 3
                                    or any(type(n) is not int or n < 0 for n in version)):
            raise ValueError('Invalid SkillCraft installation version')
    return record


def _save(state, record):
    _atomic(state / RECEIPT, (json.dumps(record, sort_keys=True) + '\n').encode())


def _warn(state, record, message=FAILURE):
    if record.get('warning') != message:
        _notify(message)
        record['warning'] = message
        _save(state, record)


def scheduler_mode():
    """Return the scheduler choice, or None when the personal choice cannot be verified."""
    if sys.platform != 'darwin':
        return 'standard'
    try:
        home = agent._home()
        if not _personal(home):
            return 'standard'
        return _read(home / STATE)['mode']
    except ERRORS:
        return None


def watch_allowed():
    return scheduler_mode() == 'autonomous'


def fallback_entry():
    """Only hand over to the independent private copy of the installed runtime."""
    try:
        home = agent._home()
        record = _read(home / STATE)
        if not _personal(home) or record['mode'] != 'autonomous' or not record.get('runtime'):
            return None
        directory = home / STATE / 'fallback'
        script = directory / record['runtime'] / 'scripts/learning.py'
        executable = agent._python()
        agent._validate_job(agent._job(home, directory, executable, script)['ProgramArguments'])
        return agent.WatchEntry(executable, script)
    except ERRORS:
        pass
    return None


def report_failure(*, unavailable=False):
    """Notify once per outage. Intentional removal and unrelated profiles are silent."""
    if not watch_allowed():
        return
    try:
        home = agent._home()
        state = home / STATE
        with agent._lock(state):
            record = _read(state)
            if record['mode'] == 'autonomous' and not agent.active():
                _warn(state, record, 'SkillCraft cannot verify a safe timer runtime. '
                      'Open a trusted SkillCraft installation to resume Learning.' if unavailable else FAILURE)
    except ERRORS:
        pass


def _timers(enabled):
    from scripts import learning_scheduler as scheduler

    try:
        if enabled:
            scheduler.ensure_fallback()
        else:
            scheduler.rearm_idle_timers()
    except ERRORS:
        # A corrupt enrollment must not roll back a verified system installation.
        pass


def _opencode_config(path, *, exact=False):
    # The native remover leaves the package in the npm cache. Read only the
    # installation list, and only if activation established its authority.
    agent._directory(path.parent)
    with agent._file(path) as config:
        data = json.load(config)
    if not isinstance(data, dict) or not isinstance(data.get('plugins', []), list):
        raise ValueError('Unknown OpenCode plugin registration format')
    specs = set()
    for item in data.get('plugins', []):
        target = item[0] if isinstance(item, list) and item else item
        if not isinstance(target, str):
            raise ValueError('Unknown OpenCode plugin registration')
        name, separator, revision = target.partition('#')
        specs.add(name.lower() + (separator + revision if exact else ''))
    return specs


def _registration(client):
    if client != 'opencode':
        return {}
    spec = os.environ.get('SKILLCRAFT_PLUGIN_SPEC', '')
    repo, separator, revision = spec.partition('#')
    name = repo.lower()
    target = name + separator + revision
    if not re.fullmatch(r'github:[a-z0-9._-]+/skillcraft', name):
        return {}
    root = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    path = root / 'opencode/opencode.json'
    try:
        if target in _opencode_config(path, exact=True):
            return {'config': str(path), 'package': name, 'target': target}
    except ERRORS:
        pass
    return {}


def _codex_registered(config, name, *, active):
    import tomllib

    agent._directory(config.parent)
    with agent._file(config) as stream:
        data = tomllib.load(stream)
    plugins = data.get('plugins', {})
    if not isinstance(plugins, dict):
        raise ValueError('Unknown Codex plugin registration format')
    selected = plugins.get(name)
    return isinstance(selected, dict) and (not active or selected.get('enabled') is True)


def _native_registration(home, client, source):
    """Bind automatic maintenance to a native user installation, never a project copy."""
    package = source.parents[1]
    if client == 'codex':
        profile = Path(os.environ.get('CODEX_HOME') or home / '.codex')
        cache = profile / 'plugins/cache'
        market, plugin, version = package.relative_to(cache).parts
        name = f'skillcraft@{market}'
        config = profile / 'config.toml'
        if (profile.is_relative_to(home) and plugin == 'skillcraft'
                and re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version)
                and _codex_registered(config, name, active=True)):
            return {'codex_config': str(config), 'codex_name': name, 'profile': str(profile)}
    elif client == 'hermes':
        profile = Path(os.environ.get('HERMES_HOME') or home / '.hermes')
        if profile.is_relative_to(home) and package == profile / 'plugins/skillcraft':
            with agent._file(package / '__init__.py'):
                return {'profile': str(profile)}
    elif client == 'opencode':
        cache = Path(os.environ.get('XDG_CACHE_HOME') or home / '.cache') / 'opencode'
        if not os.environ.get('XDG_CACHE_HOME') and package.is_relative_to(home / 'Library/Caches/opencode'):
            cache = home / 'Library/Caches/opencode'
        registration = _registration(client)
        if (registration and cache.is_relative_to(home) and package.is_relative_to(cache)
                and package.name == 'opencode-skillcraft' and package.parent.name == 'node_modules'):
            return {**registration, 'profile': str(Path(registration['config']).parent)}
    raise ValueError('Automatic scheduling requires a trusted local plugin registration')


def _remember(record, client, source, version=None, digest=None, registration=None):
    entry = {'client': client, 'version': version, 'digest': digest}
    entry.update(registration or {})
    if client == 'manual' and str(source) in record['installs']:
        entry = record['installs'][str(source)]
        entry['digest'] = digest
        entry['version'] = version
    record['installs'][str(source)] = entry
    record.pop('missing_since', None)
    record.pop('kept', None)
    return entry


def _supersedes(entry, item):
    if not item.get('pending') or not entry.get('version') or not item.get('version'):
        return False
    if entry['version'] != item['version']:
        return entry['version'] > item['version']
    # A Git update can change the OpenCode cache without a package version bump.
    return (item['client'] == entry['client'] == 'opencode' and bool(entry.get('config'))
            and item.get('config') == entry['config'] and item.get('package') == entry.get('package'))


def _installed(record, home, state, source, entry):
    _, args = agent._installed(home / agent.PLIST, home, state)
    if not args:
        raise ValueError('Scheduler plist disappeared during verification')
    entry.pop('pending', None)
    record.update(mode='autonomous', current=str(source), version=entry['version'],
                  digest=entry['digest'], runtime=Path(args[-2]).parents[1].name)
    for key, item in list(record['installs'].items()):
        if key == str(source):
            continue
        if (item['client'] == entry['client'] == 'codex' and item.get('codex_name') == entry.get('codex_name')
                and item.get('profile') == entry.get('profile')):
            try:
                agent._directory(Path(key))
            except FileNotFoundError:
                del record['installs'][key]
                continue
            except ERRORS:
                continue
        if _supersedes(entry, item):
            item.pop('pending', None)
    _save(state, record)


def manual(action, home, state, plist, domain):
    """The existing install/remove commands are explicit choices, including after a decline."""
    with agent._lock(state):
        digest = None
        if action == 'install':
            record = _read(state)
            agent._directory(agent.SOURCE)
            digest = agent._snapshot_tree(agent.SOURCE, source=True)
        attached = agent._change(action, home, state, plist, domain, expected=digest)
        if attached:
            source = agent.SOURCE
            entry = _remember(record, 'manual', source, _package_version(source), digest)
            record.pop('warning', None)
            _installed(record, home, state, source, entry)
        else:
            _save(state, {'schema': 1, 'mode': 'standard', 'installs': {}})
    if _personal(home):
        _timers(attached)
    return attached


def _package_version(source):
    """A standalone skill need not have an enclosing plugin manifest."""
    try:
        return _source_version(source, 'manual')
    except ERRORS:
        return None


def _source_version(source, client):
    """Check the packaged client that actually invoked us, never a path supplied by a project."""
    agent._directory(source)
    package = source.parent.parent
    if source != package / 'skills/skillcraft':
        raise ValueError('Expected an installed SkillCraft plugin')
    with agent._file(package / 'package.json') as stream:
        metadata = json.load(stream)
    version = metadata.get('version') if isinstance(metadata, dict) else None
    if (not isinstance(version, str) or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version)
            or metadata.get('name') != 'opencode-skillcraft'):
        raise ValueError('Invalid SkillCraft package')
    marker = {'codex': 'hooks/learning_capture.py', 'opencode': 'opencode.js', 'hermes': 'plugin.yaml',
              'manual': 'package.json'}[client]
    with agent._file(package / marker), agent._file(source / 'scripts/learning.py'):
        return [int(value) for value in version.split('.')]


def refresh_status(record, runtime):
    """Report the invoking package separately from the verified, loaded runtime."""
    installed = _package_version(agent.SOURCE)
    running = record.get('version') if runtime and runtime == record.get('runtime') else None
    result = {'installed_version': '.'.join(map(str, installed)) if installed else None,
              'running_version': '.'.join(map(str, running)) if running else None}
    if not runtime:
        return dict(result, stage='inactive')
    if not running or not installed:
        return dict(result, stage='unverified', reason='Check the package and scheduler installation record.')
    if record['installs'].get(str(agent.SOURCE), {}).get('pending'):
        if record.get('warning') == REFRESH_FAILED:
            return dict(result, stage='refresh_failed', reason=REFRESH_FAILED)
        return dict(result, stage='refresh_pending', reason='Recheck status after the trusted client finishes '
                    'updating. If it stays pending, retry scheduler-agent install from that client.')
    if installed > running:
        codex = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
        reason = (ACTIVATE_CODEX if agent.SOURCE.is_relative_to(codex / 'plugins/cache') else
                  'Start the updated trusted plugin, then check scheduler-agent status.')
        return dict(result, stage='activation_required', reason=reason)
    return dict(result, stage='current' if installed == running else 'newer_running')


def _needs_refresh(record, entry, previous, source):
    if not record.get('runtime'):
        return True
    if record.get('version') and entry['version'] < record['version']:
        return False
    if not record.get('version') or entry['version'] > record['version']:
        return True
    from scripts.scheduler_opencode import BUNDLE, needs_refresh
    runner = agent._home() / STATE / record['runtime'] / 'scripts/opencode-runner'
    if entry['client'] == 'opencode' and not (runner / BUNDLE).is_file():
        return True
    if record['digest'] == entry['digest']:
        # A new cache can restore the bytes of the running job. Confirm it
        # through the idempotent install path before clearing an older failure.
        return (any(_supersedes(entry, item) for item in record['installs'].values())
                or needs_refresh(runner))
    current = record['installs'][record['current']]
    if entry.get('config') and entry['config'] == current.get('config'):
        # A Git update can move OpenCode to a fresh cache while retaining the
        # same package version and leaving the old cache behind.
        return True
    # Do not let a pinned sibling continually roll back a same-version Git update.
    return (str(source) == record.get('current') or
            previous is not None and (previous.get('pending') or previous.get('digest') != entry['digest']) or
            not Path(record['current']).exists())


def _trusted_update(record, home, client, registration, digest):
    """A second custom profile cannot silently replace the shared runtime."""
    origin = [registration['profile'], registration.get('codex_name') or registration.get('package')]
    trusted = record.setdefault('origins', {})
    if client in trusted:
        return origin == trusted[client]
    defaults = {'codex': home / '.codex', 'hermes': home / '.hermes',
                'opencode': home / '.config/opencode'}
    if (record.get('runtime') and Path(origin[0]) != defaults[client]
            and digest != record.get('digest')):
        return False
    trusted[client] = origin
    return True


def _opencode_sources(record):
    """Only native installations previously accepted from the selected profile."""
    origin = record.get('origins', {}).get('opencode')
    for key, entry in record['installs'].items():
        if (entry['client'] == 'opencode' and entry.get('config')
                and origin == [entry.get('profile'), entry.get('package')]):
            try:
                if _present(Path(key), entry):
                    yield Path(key), entry
            except ERRORS:
                continue


def runner_dependencies(previous):
    """A trusted sibling may supply dependencies, never the new runner sources."""
    record = _read(previous.parents[2])
    if record.get('runtime') != previous.parents[1].name or record['mode'] != 'autonomous':
        return
    for source, entry in _opencode_sources(record):
        try:
            # Older receipts stored just the repository. A pinned target must
            # first be confirmed by a launch that records the full selection.
            if (entry.get('target') in _opencode_config(Path(entry['config']), exact=True)
                    and _source_version(source, 'opencode') == entry.get('version')
                    and agent._snapshot_tree(source, source=True) == entry.get('digest')):
                yield source
        except ERRORS:
            continue


def _activate(home, state, client, domain, registration):
    source = agent.SOURCE
    record = _read(state)
    if record['mode'] == 'standard':
        return False
    version = _source_version(source, client)
    plist = home / agent.PLIST
    if record['mode'] == 'new':
        # An intact pre-upgrade manual installation is already an opt-in.
        _, old = agent._installed(plist, home, state)
        if old:
            agent._validate_job(old)
        elif not _dialog(OFFER, 'Enable autonomous mode', 'Use standard mode'):
            record['mode'] = 'standard'
            _save(state, record)
            return False
        record['mode'] = 'autonomous'
        _save(state, record)

    previous = record['installs'].get(str(source))
    digest = agent._snapshot_tree(source, source=True)
    entry = _remember(record, client, source, version, digest, registration)
    trusted = _trusted_update(record, home, client, registration, digest)
    refresh = trusted and _needs_refresh(record, entry, previous, source)
    if refresh:
        entry['pending'] = True
    _save(state, record)
    if not trusted:
        return None
    if refresh:
        agent._change('install', home, state, plist, domain, expected=digest)
        _installed(record, home, state, source, entry)
    status = agent.manage('status', details=False)
    if not status['active']:
        _warn(state, record)
        return False
    if not status['opencode']['available'] and any(_opencode_sources(record)):
        _warn(state, record, status['opencode']['reason'])
        return True
    if ('warning' in record and not any(item.get('pending') for item in record['installs'].values())
            and (record['warning'] != ACTIVATE_CODEX or not _needs_activation(record))):
        del record['warning']
        _save(state, record)
    return True


def activate(client):
    if (sys.platform != 'darwin' or client not in ('codex', 'hermes', 'opencode')
            or os.environ.get('SKILLCRAFT_LEARNING_INTERNAL')):
        return
    home = agent._home()
    if not _personal(home):
        return
    state = home / STATE
    domain = f'gui/{os.getuid()}'
    try:
        if _read(state)['mode'] == 'standard':
            return
        if agent._launchctl('print', domain).returncode:
            report_failure()
            return
        try:
            registration = _native_registration(home, client, agent.SOURCE)
        except ERRORS:
            return
        with agent._lock(state):
            active = _activate(home, state, client, domain, registration)
    except ERRORS:
        if not watch_allowed():
            return
        active = agent.active()
        if active:
            with agent._lock(state):
                _warn(state, _read(state), REFRESH_FAILED)
        else:
            report_failure(unavailable=not _read(state).get('runtime'))
    if active is not None and watch_allowed() and _read(state).get('runtime'):
        _timers(True)


def _codex_replacements(source):
    # Discover an update only. No package is activated from the cache scan.
    versions = source.parents[2]
    if versions.name != 'skillcraft':
        return
    try:
        agent._directory(versions)
        for package in versions.iterdir():
            if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', package.name):
                continue
            try:
                version = _source_version(package / 'skills/skillcraft', 'codex')
                if package.name == '.'.join(map(str, version)):
                    yield version
            except FileNotFoundError:
                continue
    except FileNotFoundError:
        return


def _needs_activation(record):
    origin = record.get('origins', {}).get('codex')
    for key, entry in record['installs'].items():
        if (entry['client'] != 'codex' or not entry.get('codex_config') or not entry.get('codex_name')
                or origin != [entry.get('profile'), entry.get('codex_name')]):
            continue
        try:
            agent._directory(Path(key))
        except FileNotFoundError:
            config = Path(entry['codex_config'])
            try:
                if (Path(key).is_relative_to(config.parent / 'plugins/cache')
                        and _codex_registered(config, entry['codex_name'], active=True)
                        and any(version > record['version'] for version in _codex_replacements(Path(key)))):
                    return True
            except ERRORS:
                continue
        except ERRORS:
            continue
    return False


def _present(source, entry):
    if entry['client'] == 'codex' and entry.get('codex_config'):
        config = Path(entry['codex_config'])
        if config.name != 'config.toml' or not source.is_relative_to(config.parent / 'plugins/cache'):
            raise ValueError('Invalid Codex configuration path')
        try:
            if not _codex_registered(config, entry['codex_name'], active=False):
                return False
        except FileNotFoundError:
            return False
    if entry['client'] == 'opencode' and entry.get('config'):
        config = Path(entry['config'])
        if config.name != 'opencode.json' or config.parent.name != 'opencode':
            raise ValueError('Invalid OpenCode configuration path')
        try:
            return entry['package'] in _opencode_config(config)
        except FileNotFoundError:
            # Absence is debounced and checked again after the user responds.
            # Invalid or unreadable settings still defer the decision.
            return False
    try:
        # Only a missing path is evidence of removal. Refuse to act on an
        # unreadable installation, replacement symlink or partial update.
        agent._directory(source)
        with agent._file(source / 'scripts/learning.py'):
            return True
    except FileNotFoundError:
        if entry['client'] == 'codex':
            # Marketplace upgrades can switch cache version directories
            # before a client has opened the replacement plugin.
            return any(_codex_replacements(source))
        return False


def _last_missing(record):
    installs = record['installs']
    return bool(installs) and not any(_present(Path(key), item) for key, item in installs.items())


def _owns_runtime(home, record):
    _, args = agent._installed(home / agent.PLIST, home, home / STATE)
    return (args and record['mode'] == 'autonomous' and not record.get('kept')
            and Path(args[-2]).parents[1] == agent.SOURCE
            and record.get('runtime') == agent.SOURCE.name)


def retire():
    """Run outside the periodic launchd process so bootout cannot interrupt cleanup."""
    import fcntl

    home = agent._home()
    state = home / STATE
    if not _personal(home) or agent.SOURCE.parent != state:
        return
    agent._verify_runtime(agent.SOURCE / 'scripts/learning.py')
    fd = os.open(state / 'prompt.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'rb+') as lock:
        agent._check(os.fstat(fd), state / 'prompt.lock', private=True)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        before = _read(state)
        if not before.get('missing_since') or not _owns_runtime(home, before) or not _last_missing(before):
            return
        confirmed = _dialog(UNINSTALL, 'Remove agent', 'Keep agent')
        with agent._lock(state):
            record = _read(state)
            if (not _owns_runtime(home, record) or before.get('missing_since') != record.get('missing_since')
                    or not _last_missing(record)):
                return
            if not confirmed:
                record['kept'] = True
                _save(state, record)
                return
            agent._change('remove', home, state, home / agent.PLIST, f'gui/{os.getuid()}')
            _save(state, {'schema': 1, 'mode': 'standard', 'installs': {}})


def _maintenance(home, state):
    with agent._lock(state):
        record = _read(state)
        if record['mode'] != 'autonomous' or record.get('runtime') != agent.SOURCE.name:
            return
        changed = False
        if record.get('warning') == FAILURE:
            del record['warning']
            changed = True
        if not record.get('kept') and _last_missing(record):
            now = time.time()
            if 'missing_since' not in record:
                record['missing_since'] = now
                changed = True
            elif now - record['missing_since'] >= agent.INTERVAL_SECONDS / 2:
                subprocess.Popen([sys.executable, '-I', '-S', '-B', str(Path(__file__)), 'retire'],
                                 env={'HOME': str(home)}, cwd=state, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        elif record.pop('missing_since', None) is not None:
            changed = True
        if changed:
            _save(state, record)
        if (record.get('version') and not record.get('kept')
                and record.get('warning') in (None, ACTIVATE_CODEX)):
            if _needs_activation(record):
                _warn(state, record, ACTIVATE_CODEX)
            elif record.pop('warning', None):
                _save(state, record)


def after_tick(report):
    """Only the verified launchd entry can issue a receipt. Manual and dry ticks never do."""
    home = agent._home()
    state = home / STATE
    script = agent.SOURCE / 'scripts/learning.py'
    if (not _personal(home) or agent.SOURCE.parent != state
            or not agent.RUNTIME.fullmatch(agent.SOURCE.name)
            or report.get('dry_run')):
        raise ValueError('Invalid scheduler launch context')
    _, args = agent._installed(home / agent.PLIST, home, state)
    if not args or Path(args[-2]) != script:
        raise ValueError('The running job is no longer the installed scheduler')
    if report.get('reason') == 'registry_unavailable_or_invalid':
        raise ValueError('Scheduler registry is unavailable')
    _atomic(agent._heartbeat(script), agent.SOURCE.name.encode())
    # Installation can hold manage.lock until the first receipt has been written.
    # Housekeeping failures must not suppress the next scheduled check.
    try:
        _maintenance(home, state)
        _timers(True)
    except ERRORS:
        pass
    # A minute-aligned interactive burst can otherwise hide every free gap
    # from launchd. Only the installed job may make this extra, targeted pass.
    from scripts import learning_scheduler as scheduler

    try:
        delay = scheduler.recheck_delay(report)
        if delay >= min(agent.INTERVAL_SECONDS, scheduler.WATCH_INTERVAL_SECONDS) or not watch_allowed():
            return
        time.sleep(delay)
        if not watch_allowed() or not _personal(home):
            return
        _, current = agent._installed(home / agent.PLIST, home, state)
        if current == args:
            agent._validate_job(current)
            scheduler.tick(_retry_only=True)
    except ERRORS:
        # A concurrent reinstall or removal can invalidate the original job.
        return


if __name__ == '__main__':
    try:
        if sys.argv[1] == 'retire':
            retire()
        else:
            activate(sys.argv[1])
    except ERRORS:
        raise SystemExit(1)
