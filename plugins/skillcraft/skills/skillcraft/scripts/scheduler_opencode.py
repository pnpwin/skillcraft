"""Prepare and invoke the OpenCode runner in a private scheduler snapshot."""

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

from scripts.learning_launchagent import RUNTIME, _directory, _file, _snapshot_tree

BUNDLE = 'scheduler-runner.mjs'
NODE_RECEIPT = 'scheduler-node.json'
INTEGRITY = 'scheduler-integrity.json'
COMPILERS = ('@esbuild/darwin-arm64', '@esbuild/darwin-x64')
NODE_SEARCH = '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin'
NODE_INSTALLATIONS = tuple(map(Path, (
    '/opt/homebrew/Cellar', '/usr/local/Cellar', '/usr/local/bin', '/usr/bin', '/bin',
)))
UNAVAILABLE = ('OpenCode is waiting for its scheduler runner. Install trusted Node.js 22+ and open '
               'the updated OpenCode plugin with its locked dependencies, or reinstall scheduler-agent.')
RUNNER_ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


def _read_json(path):
    with _file(path) as stream:
        return json.load(stream)


def _node_identity(path):
    executable = path.resolve(strict=True)
    if not any(executable.is_relative_to(root) for root in NODE_INSTALLATIONS):
        raise ValueError(f'Node.js is outside the scheduler system installation paths: {executable}')
    _directory(executable.parent, interpreter=True)
    with _file(executable) as stream:
        if not os.access(executable, os.X_OK):
            raise ValueError(f'Node.js is not executable: {executable}')
        sha256 = hashlib.file_digest(stream, 'sha256').hexdigest()
    return {'path': str(executable), 'sha256': sha256}


def _check_node(node, runner):
    """Check the executable and its linked runtime before accepting a new path."""
    options = dict(cwd=runner, env={}, stdin=subprocess.DEVNULL, capture_output=True,
                   timeout=15)
    version = subprocess.run([node['path'], '--version'], check=True, **options).stdout.strip()
    match = re.fullmatch(rb'v([0-9]+)\.[0-9]+\.[0-9]+', version)
    if not match or int(match[1]) < 22:
        raise ValueError('The OpenCode runner requires Node.js 22+')
    # No request means the runner loads its imports and exits before contacting a service.
    probe = subprocess.run([node['path'], '--no-global-search-paths', BUNDLE], **options)
    if probe.returncode != 2 or b'Usage: tsx src/main.ts /absolute/request.json' not in probe.stderr.splitlines():
        raise ValueError('The OpenCode scheduler runner failed its startup check')
    if _node_identity(Path(node['path'])) != node:
        raise ValueError('The scheduler Node.js executable changed during verification')


def _system_nodes():
    for directory in NODE_SEARCH.split(os.pathsep):
        candidate = shutil.which('node', path=directory)
        if candidate:
            try:
                yield _node_identity(Path(candidate))
            except RUNNER_ERRORS:
                continue


def _find_node(runner, *, sha256=None):
    for node in _system_nodes():
        if sha256 is not None and node['sha256'] != sha256:
            continue
        try:
            _check_node(node, runner)
            return node
        except RUNNER_ERRORS:
            continue
    raise FileNotFoundError('No compatible system Node.js')


def _recorded_node(recorded, runner):
    if not isinstance(recorded, dict) or not isinstance(recorded.get('sha256'), str):
        raise ValueError('Missing scheduler Node.js identity')
    checked = recorded.pop('checked', False)
    try:
        node = _node_identity(Path(recorded['path']))
    except FileNotFoundError:
        # Homebrew can retire a Cellar path without changing the executable.
        # A worker may relocate the pin, never authorize different bytes.
        return _find_node(runner, sha256=recorded['sha256'])
    if node != recorded:
        raise ValueError('The scheduler Node.js executable changed')
    if checked is not True:  # Older snapshots checked syntax only.
        _check_node(node, runner)
    return node


def _installations(runner):
    yield runner / 'node_modules'
    package = runner.parents[3]
    if runner.parents[1] != package / 'skills/skillcraft':
        return
    try:
        manifest = _read_json(package / 'package.json')
    except (OSError, ValueError, RecursionError):
        # A standalone skill can live under an unrelated or unreadable package.
        return
    if isinstance(manifest, dict) and manifest.get('name') == 'opencode-skillcraft':
        yield package / 'node_modules'
        if package.parent.name == 'node_modules':
            yield package.parent


def dependency_names(lock):
    names = set()
    pending = set(lock['']['dependencies'])
    while pending:
        name = pending.pop()
        if not re.fullmatch(r'(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*', name):
            raise ValueError(f'Invalid OpenCode scheduler package name: {name}')
        names.add(name)
        pending.update(lock[f'node_modules/{name}'].get('dependencies', {}).keys() - names)
    return sorted(names)


def _installed_package(installations, name):
    for location in installations:
        package = location / name
        if os.path.lexists(package / 'package.json'):
            return package
    return None


def _build_bundle(source, stage):
    runner = stage / 'scripts/opencode-runner'
    lock_path = runner / 'package-lock.json'
    if sys.platform != 'darwin' or not lock_path.is_file():
        return
    source_runner = source / 'scripts/opencode-runner'
    installations = tuple(_installations(source_runner))
    lock_data = lock_path.read_bytes()
    lock = json.loads(lock_data)['packages']
    machine = platform.machine()
    compiler_name = f"@esbuild/darwin-{'x64' if machine == 'x86_64' else machine}"
    if compiler_name not in COMPILERS:
        return
    packages = {name: _installed_package(installations, name)
                for name in [*dependency_names(lock), compiler_name]}
    if not all(packages.values()) or not os.path.lexists(packages[compiler_name] / 'bin/esbuild'):
        # Codex/Hermes installations can carry a partial OpenCode package tree.
        return
    integrity = _read_json(runner / INTEGRITY)
    if integrity['lock_sha256'] != hashlib.sha256(lock_data).hexdigest():
        raise ValueError('OpenCode scheduler integrity manifest does not match the runner lockfile')

    # Compile only the copied runner and the checked, locked dependency closure.
    # No package hooks, package managers, or project configuration run here.
    modules = runner / 'node_modules'
    with tempfile.TemporaryDirectory(dir=stage.parent) as temp:
        try:
            for name, package in sorted(packages.items()):
                _directory(package)
                target = modules / name
                target.mkdir(mode=0o700, parents=True)
                if _snapshot_tree(package, target) != integrity['packages'].get(name):
                    raise ValueError(f'OpenCode scheduler dependency failed integrity verification: {name}')
            binary = modules / compiler_name / 'bin/esbuild'
            metafile = Path(temp) / 'build.json'
            subprocess.run(
                [str(binary), 'src/main.ts', '--bundle', '--platform=node', '--format=esm',
                 '--tsconfig-raw={}', '--log-level=error', '--outfile=' + BUNDLE,
                 '--metafile=' + str(metafile)],
                cwd=runner, env={}, stdin=subprocess.DEVNULL, capture_output=True,
                timeout=60, check=True,
            )
            meta = _read_json(metafile)
            for name in meta['inputs']:
                path = Path(name)
                if path.is_absolute() or '..' in path.parts or path.parts[0] not in {'src', 'node_modules'}:
                    raise ValueError('OpenCode scheduler bundle resolved inputs outside its staged runner')
            if any(not entry['path'].startswith('node:') for output in meta['outputs'].values()
                   for entry in output['imports']):
                raise ValueError('OpenCode scheduler bundle has external module dependencies')
        except subprocess.CalledProcessError as error:
            raise ValueError(f'OpenCode scheduler bundle build failed: {error.stderr.decode().strip()}') from error
        finally:
            if modules.exists():
                shutil.rmtree(modules)
    (runner / BUNDLE).chmod(0o600)


def is_snapshot(runner):
    return RUNTIME.fullmatch(runner.parents[1].name) is not None


def _retain_bundle(previous, stage):
    """Keep OpenCode support when another client refreshes identical runner inputs."""
    from scripts.learning_launchagent import _verify_runtime

    old = previous.parent / 'opencode-runner'
    new = stage / 'scripts/opencode-runner'
    if not (old / BUNDLE).is_file():
        return None
    _verify_runtime(previous)
    if _snapshot_tree(old / 'src') != _snapshot_tree(new / 'src'):
        return None
    for name in ('package.json', 'package-lock.json', INTEGRITY):
        if (old / name).read_bytes() != (new / name).read_bytes():
            return None
    with _file(old / NODE_RECEIPT, private=True) as stream:
        recorded = json.load(stream)
    with _file(old / BUNDLE, private=True) as src, (new / BUNDLE).open('xb') as dest:
        shutil.copyfileobj(src, dest)
    (new / BUNDLE).chmod(0o600)
    return recorded


def _dependency_sources(source, runner, previous):
    yield source
    if previous and (runner / 'package-lock.json').is_file():
        from scripts.learning_agent_lifecycle import runner_dependencies

        try:
            yield from (path for path in runner_dependencies(previous) if path != source)
        except RUNNER_ERRORS:
            return


def prepare_bundle(source, stage, previous=None):
    """Stage optional OpenCode support separately from the verified Python job."""
    runner = stage / 'scripts/opencode-runner'
    for generated in (BUNDLE, NODE_RECEIPT):
        if (runner / generated).exists():
            raise ValueError(f'Reserved scheduler snapshot file present in source: {generated}')
    try:
        recorded = _retain_bundle(previous, stage) if previous else None
    except RUNNER_ERRORS:
        # Discard partial copies. Only a fresh build can supply the runner now.
        (runner / BUNDLE).unlink(missing_ok=True)
        recorded = None
    if recorded is None:
        for supplier in _dependency_sources(source, runner, previous):
            try:
                _build_bundle(supplier, stage)
            except RUNNER_ERRORS:
                (runner / BUNDLE).unlink(missing_ok=True)
                continue
            if (runner / BUNDLE).is_file():
                break
    if not (runner / BUNDLE).is_file():
        return
    # Only a trusted installation can approve new bytes. Keep the verified
    # bundle and any previous pin available during a temporary Node outage.
    try:
        node = {**_find_node(runner), 'checked': True}
    except RUNNER_ERRORS:
        node = recorded or {}
        node.pop('checked', None)
    receipt = runner / NODE_RECEIPT
    receipt.write_text(json.dumps(node, sort_keys=True) + '\n', encoding='utf-8')
    receipt.chmod(0o600)


def needs_refresh(runner):
    """Rebind an updated Node on trusted activation even without a plugin bump."""
    try:
        with _file(runner / NODE_RECEIPT, private=True) as stream:
            recorded = json.load(stream)
        candidates = list(_system_nodes())
        return bool(candidates and all({**node, 'checked': True} != recorded for node in candidates))
    except RUNNER_ERRORS:
        return False


def snapshot_command(runner):
    if not is_snapshot(runner):
        return None
    bundle = runner / BUNDLE
    try:
        with _file(bundle, private=True), _file(runner / NODE_RECEIPT, private=True) as stream:
            recorded = json.load(stream)
            node = _recorded_node(recorded, runner)
    except RUNNER_ERRORS as error:
        raise RuntimeError(UNAVAILABLE) from error
    return [node['path'], '--no-global-search-paths', str(bundle)]


def snapshot_ready():
    """Return whether a previously deferred local runner can be retried."""
    try:
        snapshot_command(Path(__file__).parent / 'opencode-runner')
        return True
    except RuntimeError:
        return False


def require_runner(harnesses):
    """Wait before preparing an automatic run or swapping a skill for catalog verification."""
    if 'opencode' in harnesses:
        from scripts.learning_dispatch import current

        if current():
            snapshot_command_for_work(Path(__file__).parent / 'opencode-runner')


def snapshot_command_for_work(runner):
    from scripts.learning_dispatch import Deferred

    try:
        return snapshot_command(runner)
    except RuntimeError as error:
        raise Deferred('opencode_unavailable') from error
