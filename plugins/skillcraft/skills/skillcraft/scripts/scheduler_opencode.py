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
UNAVAILABLE = ('OpenCode runner is unavailable in this scheduler snapshot; install trusted Node.js '
               'and the locked OpenCode runner dependencies, then reinstall scheduler-agent')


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


def prepare_bundle(source, stage):
    runner = stage / 'scripts/opencode-runner'
    for generated in (BUNDLE, NODE_RECEIPT):
        if (runner / generated).exists():
            raise ValueError(f'Reserved scheduler snapshot file present in source: {generated}')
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
    candidate = shutil.which('node', path=NODE_SEARCH)
    if not candidate:
        return
    integrity = _read_json(runner / INTEGRITY)
    if integrity['lock_sha256'] != hashlib.sha256(lock_data).hexdigest():
        raise ValueError('OpenCode scheduler integrity manifest does not match the runner lockfile')
    node = _node_identity(Path(candidate))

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
            subprocess.run([node['path'], '--check', BUNDLE], cwd=runner, env={},
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=True)
        except subprocess.CalledProcessError as error:
            raise ValueError(f'OpenCode scheduler bundle build failed: {error.stderr.decode().strip()}') from error
        finally:
            if modules.exists():
                shutil.rmtree(modules)
    (runner / BUNDLE).chmod(0o600)
    receipt = runner / NODE_RECEIPT
    receipt.write_text(json.dumps(node, sort_keys=True) + '\n', encoding='utf-8')
    receipt.chmod(0o600)


def is_snapshot(runner):
    return RUNTIME.fullmatch(runner.parents[1].name) is not None


def retain_bundle(previous, stage):
    """Keep OpenCode support when another client refreshes identical runner inputs."""
    from scripts.learning_launchagent import _verify_runtime

    old = previous.parent / 'opencode-runner'
    new = stage / 'scripts/opencode-runner'
    if (new / BUNDLE).exists() or not (old / BUNDLE).exists():
        return
    _verify_runtime(previous)
    if _snapshot_tree(old / 'src') != _snapshot_tree(new / 'src'):
        raise ValueError('Refresh the scheduler from the updated OpenCode installation')
    for name in ('package.json', 'package-lock.json', INTEGRITY):
        if (old / name).read_bytes() != (new / name).read_bytes():
            raise ValueError('Refresh the scheduler from the updated OpenCode installation')
    snapshot_command(old)
    for name in (BUNDLE, NODE_RECEIPT):
        with _file(old / name, private=True) as src, (new / name).open('xb') as dest:
            shutil.copyfileobj(src, dest)
        (new / name).chmod(0o600)


def snapshot_command(runner):
    if not is_snapshot(runner):
        return None
    bundle = runner / BUNDLE
    try:
        with _file(bundle, private=True), _file(runner / NODE_RECEIPT, private=True) as stream:
            recorded = json.load(stream)
            node = _node_identity(Path(recorded['path']))
            if node != recorded:
                raise ValueError('The scheduler Node.js executable changed')
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError(UNAVAILABLE) from error
    return [node['path'], '--no-global-search-paths', str(bundle)]
