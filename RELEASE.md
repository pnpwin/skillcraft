# SkillCraft releases

## SkillCraft 0.2.9

Learning now tracks a problem from the first checked failure through a
published repair and later use. Existing projects keep their settings and
journals. This upgrade adds no required options or new permission to run
comparisons.

### Follow a repair

- Run `learning.py status PROJECT` and look under
  [current_assessment.problem_history](https://github.com/pnpwin/skillcraft/blob/v0.2.9/plugins/skillcraft/skills/skillcraft/references/continuous-outcomes.md#problem-history).
  The report shows the affected version, what supported the decision and
  why a repair might be waiting. Reading the report makes no model calls.
- With regression detection, Reflect and improvement already approved,
  a confirmed problem can use the existing queue and attempt budget.
  Repeated delivery of the same evidence keeps the same job. A confirmed
  problem alone cannot authorize publication.
- After publication, [repair status](https://github.com/pnpwin/skillcraft/blob/v0.2.9/plugins/skillcraft/skills/skillcraft/references/continuous-outcomes.md#checking-a-published-repair)
  starts at `awaiting_use`. A fresh task must check the original requirement
  before the repair can count as observed. Later feedback can show that
  the problem recurred.

### Interpret comparisons

- Periodic reviews compare uses from the same client, profile and task
  family within the relevant publication periods. Returning to an earlier
  version starts a new period. Verified Hermes imports retain their origin.
- [Follow-up decisions](https://github.com/pnpwin/skillcraft/blob/v0.2.9/plugins/skillcraft/skills/skillcraft/references/continuous-outcomes.md#choosing-an-outcome)
  can favor the published skill, its predecessor or the control without a
  skill. They abstain when the trials cannot establish an independent
  comparison. Prior results and costs remain visible. A recommendation
  does not change installed skills.
- Previously used requests and equivalent copies can no longer supply
  extra votes. The checks distinguish changed values and fields. These
  comparisons still require separate approval and can incur model costs.

### Upgrade and limits

Let active work finish. Follow the [installation instructions](https://github.com/pnpwin/skillcraft/blob/v0.2.9/README.md#install-and-configure)
and start a fresh session. Review the five SkillCraft hooks in Codex.
If you use the [macOS scheduler](https://github.com/pnpwin/skillcraft/blob/v0.2.9/plugins/skillcraft/skills/skillcraft/references/learning.md#resuming-after-login),
check that its active version matches the installed plugin.

Interrupted description confirmation and rollback reporting can resume.
A [previously finalized blocked review](https://github.com/pnpwin/skillcraft/issues/357)
can still leave a description pending. When two Hermes profiles reuse a
[tool event ID](https://github.com/pnpwin/skillcraft/issues/346), some
repair evidence can still be missed. The release checks used synthetic
tasks and journals. They do not establish an overall gain in task quality
or a reduction in model spending.

## SkillCraft 0.2.8

Learning now reports what happened after a specific version of a skill
was published. Existing enrollments need no new settings. Two optional
features can make additional model calls. Both are off by default.
If you enable either one, it can run on a scheduled pass even when
there is no new draft to prepare.

### Check the effect of a change

- Run `learning.py status PROJECT` and look for
  [current_assessment](https://github.com/pnpwin/skillcraft/blob/v0.2.8/plugins/skillcraft/skills/skillcraft/references/continuous-outcomes.md#current-assessment).
  Compare the version, client and scope. The report separates loading a
  skill, applying an instruction, completing the task and later corrections.
  It recomputes the view locally. Reading it makes no model calls.
- [Publication comparisons](https://github.com/pnpwin/skillcraft/blob/v0.2.8/plugins/skillcraft/skills/skillcraft/references/continuous-outcomes.md#publication-comparisons)
  keep the original verification results separate from later observations.
  Missing measurements stay unknown. A correction can change the current
  estimate without rewriting the publication record.
- [Periodic reviews](https://github.com/pnpwin/skillcraft/pull/296) can
  prioritize new evidence and skip redundant work. A model's opinion
  alone cannot publish a revision or roll it back. [Curator](https://github.com/pnpwin/skillcraft/pull/294)
  checks pins before replacing or rolling back a skill.

### Optional checks

- The [benefit judge](https://github.com/pnpwin/skillcraft/blob/v0.2.8/plugins/skillcraft/skills/skillcraft/references/configuration.md#optional-benefit-judge)
  assesses completed tasks under separate call and input budgets.
  When a tool reports one clear measurement, a local check can tell the
  judge whether that value occurs in the answer. The check omits raw
  tool output. A matching number alone cannot verify the result.
  OpenCode can retain the judge's prompt and reply in its session history.
- [Follow-up comparisons](https://github.com/pnpwin/skillcraft/blob/v0.2.8/plugins/skillcraft/skills/skillcraft/references/configuration.md#follow-up-comparisons)
  require separate approval and re-enrollment, even if A/B is already
  enabled. Eligible future tasks stay out of training. A blind text-only
  comparison includes a control without the skill and, for revisions,
  the previous version. The limit per journal is four calls and 512,000
  input bytes over a rolling 24 hours. Provider charges can vary.

### Capture and recovery

- Codex can recover [eligible timed-out CLI turns](https://github.com/pnpwin/skillcraft/pull/288)
  and preserve the [original Goal client](https://github.com/pnpwin/skillcraft/pull/284).
  Text-only checks omit tool declarations. Reflect can revisit a missed
  [skill name](https://github.com/pnpwin/skillcraft/pull/313) and check
  [outcome evidence](https://github.com/pnpwin/skillcraft/pull/317) before drafting.
- A [change to approved examples](https://github.com/pnpwin/skillcraft/pull/298)
  retires the previous selection. The worker [rechecks permission](https://github.com/pnpwin/skillcraft/pull/302)
  before continuing. On macOS, the CPU limit check now uses the
  [system timebase](https://github.com/pnpwin/skillcraft/pull/318).

### Evidence and upgrade

On 12 synthetic tasks, the control without a skill passed 12, and the
previous and published versions each passed 11. The pilot did not
establish an overall quality gain or lower costs. [Hermes priority](https://github.com/pnpwin/skillcraft/issues/292)
and [corrections across profiles with matching IDs](https://github.com/pnpwin/skillcraft/issues/297)
have known limits.

Let active work finish before updating. An interrupted [description
publication](https://github.com/pnpwin/skillcraft/issues/299) can remain
pending. Follow the [installation instructions](https://github.com/pnpwin/skillcraft/blob/v0.2.8/README.md#install-and-configure)
for your client and start a fresh session. In Codex, review the five
SkillCraft hooks. If you use the optional macOS job, [check its active version](https://github.com/pnpwin/skillcraft/blob/v0.2.8/plugins/skillcraft/skills/skillcraft/references/learning.md#resuming-after-login).

## SkillCraft 0.2.7

This release combines the eleven Phase 3 changes to automatic Learning.
It keeps your current permissions and adds no settings. Background A/B
remains off by default.

### What changes

- [Desktop capture](https://github.com/pnpwin/skillcraft/pull/220) associates
  typed turns with the approved workspace as you switch projects.
  If a busy journal prevents confirmation at Submit, a verified turn can
  still [pause competing background work](https://github.com/pnpwin/skillcraft/issues/237).
  After a restart or timeout, [expired turns](https://github.com/pnpwin/skillcraft/issues/249)
  stay inactive while older clients continue to read the shared scheduler registry.
  Learning [rechecks the turn's working directory](https://github.com/pnpwin/skillcraft/issues/250)
  before looking for completion after a project switch.
  [Codex Goal and Resume](https://github.com/pnpwin/skillcraft/pull/221)
  can attach verified checkpoints and the final result to the original task.
  A continuation by itself does not count as another user request.
- [Capture-only projects](https://github.com/pnpwin/skillcraft/pull/222)
  can finish an excluded turn even when optional Learning tables are absent.
  [Project and Home discovery](https://github.com/pnpwin/skillcraft/pull/223)
  keeps a known name conflict unresolved when a catalog lookup fails.
- Before creating a skill, Reflect can [check omitted catalog entries](https://github.com/pnpwin/skillcraft/pull/233)
  and resume after a budget pause. Under the existing reconsideration policy,
  it can [revisit a named local skill](https://github.com/pnpwin/skillcraft/pull/226)
  or [request missing examples](https://github.com/pnpwin/skillcraft/pull/229).
  These checks can use additional model calls. The [YAML formatter](https://github.com/pnpwin/skillcraft/pull/232)
  preserves unambiguous descriptions locally.
- When a busy journal clears, Learning checks whether it can still
  [save a Goal task](https://github.com/pnpwin/skillcraft/pull/257).
  It rechecks the selected material before [comparing sessions](https://github.com/pnpwin/skillcraft/pull/266)
  and [sending a task to Reflect](https://github.com/pnpwin/skillcraft/pull/264).
  Before a [follow-up request](https://github.com/pnpwin/skillcraft/pull/245),
  Reflect checks whether an example has since become a protected test case.
  [Catalog checks](https://github.com/pnpwin/skillcraft/pull/256) withhold
  complete copies of protected evaluation files.
- [Experience selection](https://github.com/pnpwin/skillcraft/pull/236)
  can reconsider a stronger answer to an earlier request while keeping
  repetitions in the same evidence group.
- [Local selection diagnostics](https://github.com/pnpwin/skillcraft/pull/239)
  report possible missed or unnecessary skill loads and gaps in catalog
  visibility. These signals alone cannot change or publish a skill.
- For eligible [session checks](https://github.com/pnpwin/skillcraft/pull/241),
  one fictional direct request and one nearby out-of-scope request replace
  the glossary question. The original positive remains required. This adds
  one execution per approved harness. The three probes share one group.
  The generator supports a limited set of English and Russian operations.

### Evidence and upgrade

The checks used disposable profiles and synthetic tasks. In a separate
catalog experiment, duplicate drafts fell from 6 of 12 to 0 of 12.
The additional checks increased calls on that workload. A small model
pilot scored 8 of 8 with every strategy, including the control without a
skill. It established no improvement in task quality or resource use.

Let active Reflect work finish before upgrading from 0.2.6 when possible.
An interrupted response or pending retry can [stop for review](https://github.com/pnpwin/skillcraft/blob/v0.2.7/plugins/skillcraft/skills/skillcraft/references/learning.md#reading-a-blocked-reflect-result)
if the prompt, schema or runner has changed. Learning retains the original
evidence. Check the local batch and model history before retrying.

Follow the [installation instructions](https://github.com/pnpwin/skillcraft/blob/v0.2.7/README.md#install-and-configure)
for your client. Start a fresh session. In Codex, review the five SkillCraft
hooks after updating. If you use the optional macOS job, [check its active version](https://github.com/pnpwin/skillcraft/blob/v0.2.7/plugins/skillcraft/skills/skillcraft/references/learning.md#resuming-after-login).
Review the [selection example rules](https://github.com/pnpwin/skillcraft/blob/v0.2.7/plugins/skillcraft/skills/skillcraft/references/learning.md#selection-examples-from-session-checks)
before enabling comparisons.

## SkillCraft 0.2.6

This release combines the six phase 2.6 fixes for automatic Learning.
It adds no settings or permissions.

- [macOS scheduler updates](https://github.com/pnpwin/skillcraft/pull/212)
  distinguish the installed plugin from the running LaunchAgent. The shared
  scheduler can update even when the optional OpenCode runner is unavailable.
- [Home recovery](https://github.com/pnpwin/skillcraft/pull/213) restores a
  missing registration on trusted activation when Home already allows
  background work. OpenCode needs its own Home activation.
- [Desktop capture](https://github.com/pnpwin/skillcraft/pull/214) can
  recover a completed pair on a later eligible callback. It does not import
  the entire chat history.
- [Foreground tracking](https://github.com/pnpwin/skillcraft/pull/215)
  can release waiting work when a matching native Codex completion confirms
  that an interactive turn ended without a Stop hook. Live turns keep priority.
- [Reflect recovery](https://github.com/pnpwin/skillcraft/pull/216) separates
  the queue result from the lesson decision. Eligible work that never reached
  a model can return after approval is restored. Unresolved submitted work
  stays blocked for review.
- [Codex Reflect](https://github.com/pnpwin/skillcraft/pull/217) stops a
  prolonged stream of blank output after text begins. Stopping retains
  the admitted attempt and cannot trigger an automatic retry. An unusually
  long stretch of valid JSON whitespace can also trigger the stop.

Follow the [installation instructions](https://github.com/pnpwin/skillcraft/blob/v0.2.6/README.md#install-and-configure)
for your client. Start a fresh session and check the approved hooks. For
the optional macOS job, [check its active version](https://github.com/pnpwin/skillcraft/blob/v0.2.6/plugins/skillcraft/skills/skillcraft/references/learning.md#resuming-after-login).
Review [blocked Reflect items](https://github.com/pnpwin/skillcraft/blob/v0.2.6/plugins/skillcraft/skills/skillcraft/references/learning.md#reading-a-blocked-reflect-result)
before starting new work. A local interruption cannot establish provider
charges.

## SkillCraft 0.2.0

SkillCraft gives interactive turns priority over new background calls on
a shared provider. A call already admitted can finish. Waiting for the
user's turn to finish consumes no attempt. Independent providers can keep
working. The scheduler uses comparable local timings to adjust concurrency
and looks for gaps between turns. There are no new settings to tune.

This release brings together the following changes.

- [Learning permissions and recovery](https://github.com/pnpwin/skillcraft/pull/75)
  separate capture, background work, comparisons and publication. On macOS,
  an optional login agent can resume approved work without a new chat.
- The journal records [task results and skill versions at read time](https://github.com/pnpwin/skillcraft/pull/82).
  You can [import selected history](https://github.com/pnpwin/skillcraft/pull/85)
  from Codex, OpenCode or Hermes.
- [Phase 2.5](https://github.com/pnpwin/skillcraft/compare/v0.1.8...v0.1.45)
  covers interactive priority, queue recovery, consent checks and timing
  across all four clients. [0.1.46](https://github.com/pnpwin/skillcraft/pull/200)
  prepared the version transition. The final bump adds no runtime changes.

### Upgrading

Use **Python 3.14.0 or newer** for Learning and evaluations. The plugin
declares the minimum in `plugins/skillcraft/.env`. If you set
`SKILLCRAFT_VENV`, check its interpreter too. OpenCode also needs Node.js 22+.

For installations that follow `main`, use the command for your client.
These commands follow the branch as it advances. See the
[installation guide](https://github.com/pnpwin/skillcraft/blob/v0.2.0/README.md#install-and-configure)
to pin the [0.2.0 snapshot](https://github.com/pnpwin/skillcraft/tree/v0.2.0).

- **Codex CLI and local Codex in ChatGPT Desktop** — run
  `codex plugin marketplace upgrade pnpwin`. Review the five hooks in
  `/hooks` or the desktop Hooks settings.
- **OpenCode V2** — run
  `opencode plugin update 'github:pnpwin/skillcraft#main::path:plugins/skillcraft'`.
- **Hermes Agent** — in the same profile, run `hermes plugins update skillcraft`
  and then `hermes plugins doctor skillcraft`. The recorded source must
  select the `plugins/skillcraft` directory.

Open a fresh session and verify skill discovery. Existing explicit policies
remain in effect. Learning can use model quota and publish skills.
The built-in policy and the automatic preset turn background A/B off by
default. If a policy specifies a selection mode or a legacy source list
and omits `ab_before_apply`, it still requires A/B. For the optional macOS agent,
[check its status](https://github.com/pnpwin/skillcraft/blob/v0.2.0/plugins/skillcraft/skills/skillcraft/references/learning.md#resuming-after-login)
after the updated plugin starts.

### What we verified

- Local tests used Codex CLI 0.180.0, local Codex in ChatGPT Desktop
  (embedded app server 0.180.0-alpha.5.1), OpenCode V2 2.3.0 and Hermes
  Agent 1.0.4. These are tested versions. The Desktop check covers the
  app server only. With local responders on 0.2.0, each client captured a
  tool turn. All four due tasks waited when background permission was
  withdrawn. Each finished Reflect once after permission returned. Eight
  further queue checks found no work. The responders chose to save nothing.
- In the [0.1.43 local test](https://github.com/pnpwin/skillcraft/pull/196),
  all four clients deferred a second Reflect call on the busy provider
  and allowed it on an independent provider.
- In the [0.1.44 provider trial](https://github.com/pnpwin/skillcraft/pull/197),
  all 75 foreground answers matched. Of 134 background jobs started,
  121 completed. Only 50 of 60 nonempty queues drained with complete
  receipts. Across the 37 active pairs with complete costs, the extra
  work increased total tokens every time. The trial establishes neither
  a speedup nor savings. [Interrupted runs](https://github.com/pnpwin/skillcraft/issues/198)
  limit the comparison. These tests did not measure skill quality.
- In a [macOS sleep test on 0.1.45](https://github.com/pnpwin/skillcraft/pull/199),
  four deadlines fell inside one sleep interval. A temporary login agent
  started all four tasks on the first eligible pass after wake. Eight
  subsequent checks found no duplicates. The separate [login test](https://github.com/pnpwin/skillcraft/pull/75)
  covered all four clients on `57add63`.

## Preparing a release

The Codex manifest, Hermes manifest and OpenCode package share a version.
The private OpenCode runner and the Hermes evaluation plugin keep their
own versions. Each ordinary release pull request into `main` advances the
patch by one.

For a grouped release, branch from the current `main`. Review and test
each fix in a separate pull request into that integration branch. Keep
the three manifests at the base version while merging the fixes. Once
the combined work passes acceptance, bump the version once on the
integration branch and open one release pull request into `main`.
The release workflow runs on pushes to `main` only.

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
