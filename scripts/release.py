"""Synchronize the SkillCraft package version and release a push to main."""

import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


MANIFESTS = (
    "plugins/skillcraft/.codex-plugin/plugin.json",
    "plugins/skillcraft/package.json",
    "plugins/skillcraft/plugin.yaml",
)
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
JSON_SEPARATOR = re.compile(r"\s*:\s*")
YAML_VERSION = re.compile(r"^version:[ \t]+(?P<value>[^ \t\r\n#]+)[ \t]*(?:#[^\r\n]*)?\r?$", re.M)
MAIN = "refs/heads/main"
ORIGIN_MAIN = "refs/remotes/origin/main"
FIRST_02_RUN = ".github/skillcraft-0.2.0-run"
BOT = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


class ReleaseError(Exception):
    pass


def command(*args, check=True, env=None, input=None, text=True):
    return subprocess.run(args, text=text, capture_output=True, check=check, env=env, input=input)


def git(*args, **kwargs):
    return command("git", *args, **kwargs).stdout.strip()


def resolve(ref):
    return git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")


def yaml_version(content):
    matches = list(YAML_VERSION.finditer(content))
    if len(matches) != 1:
        raise ReleaseError("Expected one top-level version field in plugin.yaml")
    return matches[0]


def manifest_version(path, content):
    version = json.loads(content).get("version") if path.endswith(".json") else yaml_version(content)["value"]
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ReleaseError(f"{path} requires a major.minor.patch version")
    return version


def manifest_content(ref=None):
    if ref is None:
        return {path: Path(path).read_bytes().decode("utf-8") for path in MANIFESTS}
    return {
        path: command("git", "show", f"{ref}:{path}", text=False).stdout.decode("utf-8")
        for path in MANIFESTS
    }


def package_version(ref=None):
    versions = {path: manifest_version(path, data) for path, data in manifest_content(ref).items()}
    if len(set(versions.values())) != 1:
        raise ReleaseError(f"SkillCraft manifests disagree: {versions}")
    return next(iter(versions.values()))


def next_patch(version):
    major, minor, patch = version.split(".")
    return f"{major}.{minor}.{int(patch) + 1}"


def versioned_json(path, content, version):
    manifest = json.loads(content)
    if manifest["version"] == version:
        return content
    manifest["version"] = version
    for token in JSON_STRING.finditer(content):
        if json.loads(token[0]) != "version":
            continue
        separator = JSON_SEPARATOR.match(content, token.end())
        value = separator and JSON_STRING.match(content, separator.end())
        if value:
            start, end = value.span()
            updated = content[:start] + json.dumps(version) + content[end:]
            if json.loads(updated) == manifest:
                return updated
    raise ReleaseError(f"Could not replace the top-level version in {path}.")


def versioned_manifests(contents, version):
    updated = {}
    for path, content in contents.items():
        if path.endswith(".json"):
            updated[path] = versioned_json(path, content, version)
        else:
            start, end = yaml_version(content).span("value")
            updated[path] = content[:start] + version + content[end:]
    return updated


def release_state(ref):
    """Read the run that reserved patch zero from this exact Git snapshot."""
    version = package_version(ref)
    entry = git("ls-tree", ref, "--", FIRST_02_RUN)
    if version.startswith("0.1.") and not entry:
        return version, 0
    if version.startswith("0.2.") and entry.startswith("100644 blob "):
        number = command("git", "show", f"{ref}:{FIRST_02_RUN}", text=False).stdout
        if re.fullmatch(rb"[1-9][0-9]*\n", number):
            return version, int(number)
    raise ReleaseError(f"Unexpected version {version} or invalid {FIRST_02_RUN}.")


def bump(base, *, start_02=False):
    package_version()
    previous, first = release_state(base)
    if start_02 and first:
        raise ReleaseError("The 0.2 series has already started.")
    version = "0.2.0" if start_02 else next_patch(previous)
    contents = versioned_manifests(manifest_content(), version)
    if start_02:
        marker = Path(FIRST_02_RUN)
        if marker.parent.is_symlink() or marker.is_symlink():
            raise ReleaseError(f"Expected a regular file at {marker}.")
        marker.parent.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=marker.parent) as temp:
            path = Path(temp) / marker.name
            path.write_bytes(f"{int(previous.split('.')[-1]) + 1}\n".encode("ascii"))
            path.replace(marker)
    for path, content in contents.items():
        Path(path).write_bytes(content.encode("utf-8"))
    print(version)
    return version


def release_versions(base, head, run_number=None):
    """Return the manifest version and the version reserved for this push."""
    previous, old_first = release_state(base)
    current, first = release_state(head)
    series, patch = previous.rsplit(".", 1)
    if first != old_first:
        if old_first or current != "0.2.0" or first != int(patch) + 1:
            raise ReleaseError(f"Only the initial 0.2.0 release can set {FIRST_02_RUN}.")
        if run_number is not None and run_number != first:
            raise ReleaseError(f"Expected workflow run {first} for 0.2.0, got {run_number}.")
        return current, current

    expected = next_patch(previous)
    if current != expected and not (run_number is not None and current == previous):
        raise ReleaseError(
            f"Expected SkillCraft {expected} for this update, found {current}. "
            "Update your branch from main, run 'python3 scripts/release.py bump origin/main', "
            "then commit all three manifests."
        )
    if run_number is None:
        return current, current
    # Concurrent pushes can share the same base version. Reserve a distinct
    # patch for each run even if a newer push finishes first.
    reserved = run_number - first
    if reserved <= int(patch):
        raise ReleaseError(f"Workflow run {run_number} cannot advance SkillCraft {previous}.")
    return current, f"{series}.{reserved}"


def check_version(base, head):
    actual, _ = release_versions(base, head)
    print(actual)
    return actual


def require_ancestor(ancestor, descendant, error):
    if command("git", "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode:
        raise ReleaseError(error)


def refresh_main():
    git("fetch", "--no-tags", "origin", f"+{MAIN}:{ORIGIN_MAIN}")
    return resolve(ORIGIN_MAIN)


def remote_tag(tag):
    ref = f"refs/tags/{tag}"
    lookup = command("git", "ls-remote", "--refs", "--exit-code", "origin", ref, check=False)
    if lookup.returncode == 2:
        return None
    lookup.check_returncode()
    git("fetch", "--no-tags", "origin", ref)
    return resolve("FETCH_HEAD")


def create_version_commit(head, version):
    """Build the same version-only child for every attempt of a push."""
    contents = versioned_manifests(manifest_content(head), version)
    timestamp = git("show", "-s", "--format=%cI", head)
    with TemporaryDirectory() as temporary:
        env = {
            **os.environ,
            "GIT_INDEX_FILE": str(Path(temporary) / "index"),
            "GIT_AUTHOR_NAME": BOT,
            "GIT_AUTHOR_EMAIL": BOT_EMAIL,
            "GIT_COMMITTER_NAME": BOT,
            "GIT_COMMITTER_EMAIL": BOT_EMAIL,
            "GIT_AUTHOR_DATE": timestamp,
            "GIT_COMMITTER_DATE": timestamp,
        }
        git("read-tree", head, env=env)
        for path, content in contents.items():
            mode = git("ls-tree", head, "--", path).split()[0]
            blob = git("hash-object", "-w", "--stdin", input=content.encode("utf-8"), text=False)
            blob = blob.decode("ascii")
            git("update-index", "--cacheinfo", f"{mode},{blob},{path}", env=env)
        tree = git("write-tree", env=env)
        return git("commit-tree", tree, "-p", head, "--no-gpg-sign", "-m", f"Release SkillCraft v{version}", env=env)


def release_info(repository, tag):
    return command(
        "gh", "release", "view", tag, "--repo", repository, "--json", "tagName,isDraft,isPrerelease",
        check=False,
    )


def require_published_release(tag, result):
    result.check_returncode()
    data = json.loads(result.stdout)
    if data["tagName"] != tag or data["isDraft"] or data["isPrerelease"]:
        raise ReleaseError(f"GitHub has no matching published stable release for {tag}.")


def ensure_github_release(repository, tag):
    result = release_info(repository, tag)
    if result.returncode:
        created = command(
            "gh", "release", "create", tag, "--repo", repository, "--verify-tag", "--latest=false",
            "--title", f"SkillCraft {tag}", "--generate-notes", check=False,
        )
        result = release_info(repository, tag)
        if result.returncode:
            created.check_returncode()
    require_published_release(tag, result)
    print(f"Published SkillCraft {tag}")


def promote_latest(repository):
    tip = refresh_main()
    version, _ = release_state(tip)
    tag = f"v{version}"
    if remote_tag(tag) != tip:
        print(f"Latest unchanged. Main tip {tip} has no matching release tag.")
        return
    result = release_info(repository, tag)
    if result.returncode and "release not found" in result.stderr.lower():
        print(f"Latest unchanged. {tag} is awaiting publication.")
        return
    require_published_release(tag, result)
    if refresh_main() != tip:
        print("Latest unchanged. Main advanced while checking the release.")
        return
    command("gh", "release", "edit", tag, "--repo", repository, "--latest")
    print(f"Latest release is {tag}")


def push_version(head, tip, tag, expected):
    tag_ref = f"{expected}:refs/tags/{tag}"
    if expected != head and tip == head:
        # The lease enforces an exact expected tip, including during a rewind.
        if git("rev-list", "--parents", "-n", "1", expected).split()[1:] != [head]:
            raise ReleaseError("The version commit must be a direct child of the triggering commit.")
        push = command(
            "git", "push", "--atomic", f"--force-with-lease={MAIN}:{head}", "origin",
            f"{expected}:{MAIN}", tag_ref, check=False,
        )
        target = remote_tag(tag)
        if target is not None:
            return target
        tip = refresh_main()
        require_ancestor(head, tip, "The pushed commit is outside the current main history.")
        if tip == head:
            raise ReleaseError(
                f"Git rejected appending the version commit for {tag}: {push.stderr.strip()}\n"
                "Check repository rules and rerun this workflow. Include the patch bump in future protected updates."
            )
    # Main already contains a newer commit. Publish the exact snapshot for this push.
    push = command("git", "push", "origin", tag_ref, check=False)
    target = remote_tag(tag)
    if target is None:
        raise ReleaseError(f"Git rejected publishing {tag}: {push.stderr.strip()}")
    return target


def publish(before, after, repository, run_number):
    tip = refresh_main()
    base, head = resolve(before), resolve(after)
    if base == head:
        raise ReleaseError("The push did not advance main.")
    require_ancestor(base, head, "Main history was rewritten. Verify the push before publishing.")
    require_ancestor(head, tip, "The pushed commit is outside the current main history.")
    current, version = release_versions(base, head, run_number)
    tag = f"v{version}"
    expected = head if current == version else create_version_commit(head, version)
    target = remote_tag(tag)
    if target is None:
        target = push_version(head, tip, tag, expected)
    if target != expected:
        raise ReleaseError(f"Tag {tag} already points to {target}, which does not match main update {head}.")
    require_ancestor(head, refresh_main(), "The pushed commit is outside the current main history.")
    ensure_github_release(repository, tag)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    check = subparsers.add_parser("check", help="Validate a patch or the transition to 0.2.0 at two Git refs")
    check.add_argument("base")
    check.add_argument("head")
    bump_parser = subparsers.add_parser("bump", help="Prepare the next version in the working tree")
    bump_parser.add_argument("base")
    bump_parser.add_argument("--start-0.2", dest="start_02", action="store_true",
                             help="Start 0.2.0 and record its expected workflow run")
    release = subparsers.add_parser("publish", help="Publish a push to main")
    release.add_argument("before")
    release.add_argument("after")
    release.add_argument("repository")
    release.add_argument("run_number", type=int)
    latest = subparsers.add_parser("latest", help="Mark the release of the current main tip as Latest")
    latest.add_argument("repository")
    args = parser.parse_args()
    try:
        if args.action == "check":
            check_version(resolve(args.base), resolve(args.head))
        elif args.action == "bump":
            bump(resolve(args.base), start_02=args.start_02)
        elif args.action == "publish":
            publish(args.before, args.after, args.repository, args.run_number)
        else:
            promote_latest(args.repository)
    except subprocess.CalledProcessError as error:
        stderr = error.stderr.decode("utf-8", errors="replace") if isinstance(error.stderr, bytes) else error.stderr
        parser.exit(1, f"SkillCraft release: {stderr.strip() or error}\n")
    except (ReleaseError, OSError, ValueError) as error:
        parser.exit(1, f"SkillCraft release: {error}\n")


if __name__ == "__main__":
    main()
