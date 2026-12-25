# SkillCraft releases

The Codex manifest, Hermes manifest and OpenCode package share a version.
The private OpenCode runner and the Hermes evaluation plugin keep their
own versions. Each ordinary pull request advances the patch by one.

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

## Start the 0.2 series once

Use a dedicated release PR for 0.2.0. Wait for the last 0.1 release to
finish. Check that the release tag points to the current main tip and its
patch number equals the latest **Release SkillCraft** run number. Keep
other pushes off main during this transition. From the updated branch run
the following commands in place of the ordinary bump.

```sh
git fetch origin main
python3 scripts/release.py bump origin/main --start-0.2
```

Commit all three manifests and `.github/skillcraft-0.2.0-run`. This file
records the expected run number for 0.2.0, one more than the last 0.1
patch. It contains decimal digits followed by a single LF. If main
advances before merge, update the branch and repeat the
transition command. After the transition, leave this file unchanged and
use the ordinary bump command for 0.2.1 and later patches.

CI checks the file and manifests at both Git revisions. The publisher
also checks the actual run number on the transition push. If it differs,
stop further releases and reconcile the push history with the workflow
counter before proceeding. A retry preserves the original number.

## Publishing

Each push that starts **Release SkillCraft** reserves a version from its
workflow run number N. For 0.1 the version is 0.1.N. Starting with the
recorded run R, the version is 0.2.(N − R). For example, if run 47 starts
the series, runs 47 and 48 publish 0.2.0 and 0.2.1. A retry uses the same
number and triggering commit. The publisher reads the series from that
push's Git revisions, so a delayed 0.1 release keeps its original number.
Preserve the workflow's GitHub identity and push-only main trigger.
A canceled or failed run can leave a gap until rerun.

An ordinary push can keep the previous version or include the next patch.
The publisher rejects a manual jump of multiple patches. When the triggering
commit carries the reserved version, the workflow tags it directly.
If its version is behind, the workflow creates a deterministic child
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
