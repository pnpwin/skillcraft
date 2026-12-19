#!/usr/bin/env python3
"""Refresh scheduler-integrity.json after updating the OpenCode runner lockfile.

Run python3 scripts/generate_scheduler_opencode_integrity.py from this checkout.
This development command downloads the lockfile's npm tarballs, checks each
archive against its SHA-512 SRI, and records the scheduler copy digests. A
scheduler installation consumes the checked-in manifest offline.
"""

import base64
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import sys
import tarfile
import tempfile
from urllib.parse import urlsplit
from urllib.request import urlopen

SKILL = Path(__file__).resolve().parents[1] / 'plugins/skillcraft/skills/skillcraft'
sys.path.insert(0, str(SKILL))
from scripts.learning_launchagent import _snapshot_tree
from scripts.scheduler_opencode import COMPILERS, INTEGRITY, dependency_names


def archive_digest(package, destination):
    url = package['resolved']
    if urlsplit(url).scheme != 'https' or urlsplit(url).netloc != 'registry.npmjs.org':
        raise ValueError(f'Expected an HTTPS npm registry tarball: {url}')
    with urlopen(url, timeout=30) as response:
        archive = response.read()
    sri = 'sha512-' + base64.b64encode(hashlib.sha512(archive).digest()).decode('ascii')
    if sri != package['integrity']:
        raise ValueError(f'Lockfile integrity check failed for {url}')

    seen = set()
    with tarfile.open(fileobj=io.BytesIO(archive), mode='r:gz') as files:
        for member in files:
            path = PurePosixPath(member.name)
            if (not path.parts or path.parts[0] != 'package' or '..' in path.parts
                    or path in seen):
                raise ValueError(f'Unexpected npm tarball path: {member.name}')
            seen.add(path)
            target = destination.joinpath(*path.parts[1:])
            if member.isdir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
            elif member.isfile() and len(path.parts) > 1:
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with files.extractfile(member) as stream:
                    target.write_bytes(stream.read())
                target.chmod(0o600 | (member.mode & 0o100))
            else:
                raise ValueError(f'Unsupported npm tarball entry: {member.name}')
    with tempfile.TemporaryDirectory() as projection:
        return _snapshot_tree(destination, Path(projection))


def main():
    runner = SKILL / 'scripts/opencode-runner'
    lock_data = (runner / 'package-lock.json').read_bytes()
    lock = json.loads(lock_data)['packages']
    digests = {}
    for name in sorted([*dependency_names(lock), *COMPILERS]):
        with tempfile.TemporaryDirectory() as temporary:
            digests[name] = archive_digest(lock[f'node_modules/{name}'], Path(temporary))
    manifest = {'lock_sha256': hashlib.sha256(lock_data).hexdigest(), 'packages': digests}
    (runner / INTEGRITY).write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')


if __name__ == '__main__':
    os.umask(0o077)
    main()
