# Linked skill publication

A local skill uses its regular Learning publication rules. A linked skill
must first be discoverable through an approved `linked_skill_roots` entry.
The project owner can then authorize publication for one exact linked source
in `.skillcraft/learning.json`. Use the source checkout's canonical paths.

```json
{
  "selection": "all",
  "linked_skill_roots": ["/work/shared/skills"],
  "skills": {
    "incident-summary": {
      "source": ".agents/skills/incident-summary",
      "linked_publication": {
        "mode": "linked_proposal",
        "target": "/work/shared/skills/incident-summary",
        "patch_root": "/work/shared"
      }
    }
  }
}
```

Merge these fields into an existing authored project policy with the relevant
Learning and model settings. Run `python3 scripts/learning.py enable /work/project`
from the SkillCraft package after changing the policy. The project approval
records the selected alias, mode, exact target and optional patch root.
An approved discovery root and project-wide `automation.auto_apply` do not
grant writes to a linked source. An alias that resolves to another directory
loses its publication approval, including when both directories have equal
content.

## Shared source proposal

For a shared checkout, `proposal.json` includes a local `pull_request` draft
with a title, completed checks, and base, candidate and patch digests.
Review that field and `change.patch` before using the repository's normal
review process. The rest of the receipt stays private. No branch or remote
pull request is created by the worker.

Use `linked_proposal` for a source maintained through a separate review process.
SkillCraft can export a reviewed text revision from scheduled A/B, Reflect
owner corrections, or ordinary Reflect with two independently verified results
on distinct inputs bound to the same skill version. An ordinary Reflect
suggestion requires an exact replacement in the body of `SKILL.md`.
Suggestions based only on dialogue, partial diagnostic evidence and generated
scripts require separate owner review.

The proposal stays in private Learning state. The batch result has paths to
`change.patch` and `proposal.json`. The latter records the rationale when
available, source and candidate hashes, file-mode hashes, independent review
receipt, and patch SHA-256. Reflect places them under
`linked-patches/<lesson_id>/`. The scheduled revision worker writes them
alongside its revision report and A/B results. Provide the patch and a
sanitized explanation of its checks to the source owner. The proposal record
and judge logs may contain private paths or evidence.

`patch_root` controls patch paths. Set it to the checkout root to prepare a
separate change for owner review. If omitted, apply from the skill directory.
SkillCraft checks reconstruction against a frozen source snapshot. The source
owner can check the live checkout before applying.

```sh
cd /work/shared
git apply --check /path/to/change.patch
git apply /path/to/change.patch
```

Use the shared repository's existing tests and review process for the change.
Proposal generation has no commit, push or pull request submission step.

## Separately approved source

Use `linked_auto_apply` only for an exact source whose owner permits direct
publication. Normal project `automation.improve` and `automation.auto_apply`
also have to allow it. Reflect requires `automation.reflect` and applies an
owner correction directly only when the policy permits skipping A/B and no
protected behavior cases require it. Ordinary instrumental Reflect exports
a checked proposal for the source owner. Scheduled A/B revisions still use
the configured behavior and trigger gates.

A Curator pin on the owner's exact local source prevents an automatic
replacement through another project's alias. This also covers native skill
directories without a Learning enrollment. When the pin is present at
export, SkillCraft keeps the reviewed patch for the owner.
It checks the pin again before exchanging directories.

The source and private state must share a filesystem supporting atomic
directory exchange. Before activation, SkillCraft revalidates the approval,
alias, snapshot hashes, file modes, and independent review. It checks the
native catalog against the activated hash and restores the previous tree if
the check fails and the tree still matches the publication. On recovery it
reuses a completed catalog receipt or restores an interrupted unverified swap
using the private pre-swap intent, even if enrollment was revoked. Recovery
can only restore the exact previous snapshot over its unchanged, unverified
replacement. OpenCode probes the approved project alias against the canonical
source in a disposable catalog.

Use `python3 scripts/learning.py rollback /work/project --linked LESSON_ID`
for a Reflect publication, or the numeric revision through the usual
`rollback` command for a scheduled revision. The source approval must still
match, and rollback refuses to overwrite a subsequently edited source.
