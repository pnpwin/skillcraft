# SkillCraft releases

Each push to main should advance the SkillCraft patch version once. The Codex
manifest, Hermes manifest, and OpenCode package use the same version. The
private OpenCode runner and the Hermes evaluation plugin keep their own
versions.

Update the pull request branch from main, then run these commands from the
repository root and commit the resulting manifest changes.

```sh
git fetch origin main
python3 scripts/release.py bump origin/main
```

The **SkillCraft version** CI check verifies the proposed merge result against
its base. If main changes before merge, update the branch and rerun the bump
against the new base. Require an up-to-date branch with this check if enforcing
the version gate through repository rules.

## Publishing

Each push that starts **Release SkillCraft** reserves patch number N from that
workflow's run number, starting at GitHub's run 1 for version 0.1.1. A retry of
the same run keeps its number and triggering commit. Preserve this workflow's
GitHub identity and push-only main trigger to keep the counter aligned with
the release series. A canceled or failed run can leave a gap until rerun.

When the triggering commit already carries version 0.1.N, the workflow tags it
directly. If its version is behind, the workflow creates a deterministic child
commit containing only the three manifest version changes. While the triggering
commit is still the tip of main, the workflow pushes its child and the tag
atomically. The Git lease requires the exact expected tip, and the child
advances main by fast-forward. If a newer push already advanced main, the
workflow publishes the older push's versioned child through its own tag only.
The newer push is responsible for advancing the version on main.

The workflow verifies the remote tag and publishes the GitHub Release. A
separate serialized job checks the current tip of main and marks its published
release as Latest. An older versioned snapshot reachable only through its tag
is available as a release. The GitHub Actions token's pushes start no
additional release workflow.

Rerun the same job after a transient Git or GitHub failure. An existing tag
must point to the exact expected commit, and an existing release must match the
tag and be published. If repository rules block the atomic main update while
the triggering commit is still the tip, the release job fails with the Git
error. Include the patch bump before merging into a branch with restricted
pushes. If GitHub skips a push workflow or rules rewrite main history, this
workflow cannot recover a missing event or release a commit removed from main.
