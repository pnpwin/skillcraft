# Configuration reference

Compact reference for user-facing SkillCraft settings. The [Learning guide](learning.md),
[Codex runner guide](codex-runner.md), [OpenCode runner guide](opencode-runner.md),
[Hermes runner guide](hermes-runner.md), and [schema guide](schemas.md) explain
workflows and contracts in more detail.
The [workflow diagrams](workflows.md) show where key options change execution.

## Choose an operating mode

For authoring, use the registered skill in a fresh local session. Resolve
resources relative to its installed `SKILL.md`. For evaluation, choose an
authorized runner. Native plugins activate the built-in Learning policy for
eligible scopes. Use explicit enrollment for a standalone installation or an
authored Learning policy. Choose a per-skill checkpoint workflow or a
[scheduled batch](#scheduled-automation) when configuring that policy.

Set `SKILLCRAFT` to the absolute directory containing the loaded `SKILL.md`.
For a standalone copy, run `export SKILLCRAFT="$PWD/.agents/skills/skillcraft"`
from its project root. The Git plugin includes a Python dependency fallback.
Use a fresh directory for an optional Python environment. Select Python
3.14.0 or newer. Continue with installation only if the version check succeeds.
The last command installs the standalone OpenCode runner.

```sh
export SKILLCRAFT_VENV="${SKILLCRAFT_VENV:-${XDG_DATA_HOME:-$HOME/.local/share}/skillcraft/venv}"
python3.14 -m venv "$SKILLCRAFT_VENV"
"$SKILLCRAFT_VENV/bin/python" -IB "$SKILLCRAFT/scripts/python_runtime.py"
"$SKILLCRAFT_VENV/bin/python" -m pip install -r "$SKILLCRAFT/requirements.txt"
npm --prefix "$SKILLCRAFT/scripts/opencode-runner" ci  # standalone OpenCode runner
```

Use the virtual environment's Python if you created one. Give each
experiment a new workspace outside deployable resources, for example
`<project>/.agents/skillcraft-workspaces/<skill-id>/iteration-NNN/`.

For an interactive evaluation, select the harness and model with the runner CLI
and run its guide's connection check. For automatic revisions, use the enrolled
skill's `harnesses` and `optimizer` settings. Codex uses the selected Codex
profile, OpenCode uses the selected server, and Hermes uses the selected signed-in
Hermes profile. A custom permissions profile applies only to OpenCode.

## Learning configuration

Put project configuration in `<project>/.skillcraft/learning.json`. Home-wide
configuration lives at `~/.skillcraft/learning.json`. Both use schema version 1.
The home file must set `scope` to `home`. Project configuration has precedence
over home configuration: the closest `.skillcraft/learning.json` walking up
from the current directory is used. An enabled project file is used, while a
disabled project file stops home fallback. Home fallback also stops at a
project marker (`.git`, `.hg`, `.svn`, or `AGENTS.md`) or a mount point.
### Built-in Learning policy

After native plugin activation, a new eligible scope uses `selection: all`,
session and evaluation sources, `create`, `improve`, `reflect`, `auto_apply`,
and periodic evidence review. Built-in `ab_before_apply` is `false`. Existing
authored configurations use their own defaults and keep their recorded approvals.
Inspect the effective policy through `learning.py status PROJECT`.

The local OpenCode service can also activate Home after a confirmed project
turn with a model. SkillCraft checks the private same-process service
registration, the active official Git package and its skill path in the Home
catalog, and the model returned for the Home Location. Home keeps a separate
policy and journal. If the check cannot confirm Home from the project, an
ordinary turn in the Home Location can activate it directly.

User-wide preferences go in `~/.config/skillcraft/learning-defaults.json`.
`enabled: false` suspends Learning. `exclude` lists exact skill IDs and adds
to project exclusions. `ab_before_apply: true` opts built-in scopes into A/B.
`linked_skill_roots` lists absolute roots for read-only evidence in built-in
scopes. Reflection and independent review may use model quota even when A/B
is off. A/B adds comparison requests. Dataset and fixture approval remains
part of an authored policy.

A managed Codex scope records its native profile for background authentication.
See [native profile credentials](learning.md#automatic-learning-after-activation).

The active Learning policy also covers automatic creation of new skills with
template-generated or custom scripts. New script bundles inherit `defaults.editable`.
An explicit empty list denies every path in such a bundle. The built-in policy includes
`scripts/*` and enables creation, Reflect, and auto-apply with A/B disabled.
See the [new script bundle instructions](learning.md#automatic-learning-after-activation).

An approved project can forward a portable correction for a proven home skill to
an independently enrolled home scope. Both policies must enable session learning,
Reflect, improvement, capture and background work. Automatic Hermes delivery
also requires the originating profile's current approval and `--auto-import`.
Turning off background work still permits local capture when authorized.
The owner controls editable paths, comparison and publication separately.
See [how cross-scope corrections are checked](learning.md#cross-scope-corrections).


This project configuration enables capture for one skill.

```json
{
  "schema_version": 1,
  "enabled": true,
  "sources": ["sessions", "evals"],
  "skills": {
    "example-skill": {"source": ".agents/skills/example-skill"}
  }
}
```

### Root fields

| Field | Values and default | Notes |
|---|---|---|
| `schema_version` | Required: `1` | Other versions are rejected. |
| `enabled` | Must be `true` to collect. Absent behaves as disabled | Set false to suspend collection. |
| `scope` | `project` (default) or `home` | `home` is valid only in the home configuration. |
| `sources` | List of `sessions` and `evals`. Default both. | `["evals"]` collects evaluation evidence only. An empty list collects neither. Hermes enrollment requires `sessions`. |
| `automation` | Optional Learning automation object. | Approves [early reflection and scheduled batches](#scheduled-automation) for the enrolled scope. |
| `selection` | `all` (default) or `explicit` | `all` discovers eligible local skills on each call. If omitted with a `skills` entry containing `source`, the policy keeps the legacy `explicit` allowlist. Explicit selection requires at least one source. |
| `skills` | Object keyed by exact skill ID. Default `{}` | Pins/overrides settings for IDs. With `selection: explicit`, each entry needs `source`. With `all`, `source` pins a duplicate ID to one discovered path, including an approved symlink. |
| `exclude` | List of exact skill IDs. Default `[]` | Only valid with `selection: all`. |
| `defaults` | Skills-settings object. Default `{}` | Only valid with `selection: all`. Merged first, then a matching `skills` entry overrides it. Cannot contain `source` or `linked_target`. |
| `hermes_skill_home` | Home-relative directory. Default for shared Learning is `.hermes`. | Only valid with `scope: home` and `selection: all`. Selects the Hermes profile whose `skills/` directory shared Learning discovers. The native Hermes plugin uses the active profile. |
| `linked_skill_roots` | List of absolute source-directory paths. Default `[]`. | Only valid with `selection: all`. Eligible skill links must resolve under an approved root. Snapshot access alone keeps linked sources read-only. See linked_publication for a separate grant. |

`learning.py status PATH` lists the local targets under `approved_skills`.
The broader `skills` inventory can also include links under approved roots.
Local membership follows the approved scope and exclusions. Automatic work
still requires the applicable automation flags, evidence and publication checks.
A source list without `selection` remains closed. To discover other skills
alongside pinned sources, set `selection: all` and enable the policy again.

A `source` pin selects a path within one scope. Project Reflect also checks
Home for a conflicting name. If that check is incomplete, the pin alone
cannot authorize a revision or a new skill with that name.

Project discovery checks `.agents/skills`, `.codex/skills`, `.hermes/skills`,
`.opencode/skills`, and `opencode/skills` relative to the project. Home discovery
checks the equivalents under `HOME`, including `~/.codex/skills` and the default
`~/.hermes/skills`, plus `~/.config/opencode/skills`.

In a Hermes home-scope session, the active profile's `skills/` replaces
`~/.hermes/skills`. For `hermes -p work`, this is usually
`~/.hermes/profiles/work/skills`. For shared Learning outside the Hermes
plugin, set `"hermes_skill_home": ".hermes/profiles/work"` in the home
configuration to select the same source for import and revision. This setting
does not select the model or its credentials. See
[named-profile enrollment](learning.md#home-configuration).

Hermes skill roots allow one category level. Discovery stays under the
enrolled project or home directory. To include a skill from a profile located
outside `HOME`, use an eligible skill symlink and an approved
`linked_skill_roots` entry. Managed installs, bundled skills and nested Git
checkouts are excluded. If an ID has several eligible targets, pin its `source`
or exclude it. Multiple aliases of the same target count once.

With `selection: all`, a missing optional root is normal. If Learning cannot
read a known skill's `SKILL.md`, it skips that ID for the current scan. If it
cannot determine which IDs a root or a Hermes category contains, it skips all
unpinned IDs in that scope. A pin still requires a readable, eligible source
at the exact path. Learning never substitutes a sibling for a failed pin.
The next scan checks the paths again without changing the enrollment.
If a scan or its final check fails, an earlier read of an excluded ID can
still block capture. This includes a reported read under an approved linked
root when an unreadable directory could contain its alias. A complete scan
uses the verified sources. These checks never grant permission to use or
change a skill.

Symlinked skill roots are reviewed before use. In an interactive terminal,
`enable PROJECT` asks about candidate roots on stderr and prints the result JSON
to stdout. Enter skips adding all candidates. Confirm selections with candidate
numbers separated by commas or spaces. EOF or Ctrl-C cancels. In a non-interactive
terminal with no flags, linked roots are not added. For a read-only preview,
`enable PROJECT --preview-linked-roots` prints `candidates` (`root` and
`links[].source/target`) and `preview_sha256`, for example.

```json
{"candidates": [{"root": "/absolute/source/skills", "links": [{"source": ".agents/skills/example", "target": "/absolute/source/skills/example"}]}], "preview_sha256": "DIGEST"}
```

Approve one or more displayed root paths by repeating
`--approve-linked-root ABSOLUTE_ROOT` and supply that digest with
`--linked-roots-preview-sha256 DIGEST`. Only approved roots are used. Preview
cannot be combined with approvals or `--auto-import`. Run a separate actual
Hermes enrollment with `--auto-import` if desired. The same flags are available
through `hermes skillcraft enable`. A Hermes refresh only carries prior shared
approval forward when that enrollment is already active. Other profiles must be
enabled again after a configuration change.

### Scheduled automation

Set these fields inside `automation`.

| Field | Default | Meaning |
| --- | --- | --- |
| `create` | `false` | Prepare a new skill from qualifying topic evidence. Reflect formats the name and description locally. Ambiguous metadata stays in review. Requires `selection: all`. |
| `reflect` | `false` in authored policies. The automatic preset sets `true`. | Review a newly confirmed lesson after its completed turn and accumulated lessons in the due batch. Requires `create` or `improve`. |
| `improve` | `false` | Prepare a revision from reproducible evidence for a current enrolled version. |
| `auto_apply` | `false` | Allow eligible candidates to publish after their evaluation and native checks pass. For scheduled revisions this setting controls publication, and a linked source also needs a separate exact grant. Requires `create` or `improve`. |
| `permissions` | Existing policy | Optional boolean [operation permissions](#learning-permissions). |
| `benefit_judge` | Disabled | Optional [independent assessment of delivered work](#optional-benefit-judge) with two required budgets. |
| `followup_comparisons` | Disabled | Optional [permission to compare later tasks](#follow-up-comparisons) for a verified publication. |
| `ab_before_apply` | `false` for the automatic preset, built-in policy and implicit local `all`. Authored policies with an explicit selection mode or a legacy source list retain `true` when omitted. | With `true`, text drafts need their usual A/B and selection checks, and eligible script revisions add text-only A/B on approved independent cases to static validation and independent diff review. With `false`, background Reflect reviews completed journal tasks without pre-approved topic train/holdout cases. It checks existing coverage and applies evidence criteria. Eligible lessons use shared application when Reflect, the applicable creation or improvement operation, and `auto_apply` are enabled. One directly inspectable answer or demonstrated correction can support a narrow SKILL.md change after independent examination and separate diff review. Ordinary script and reference revisions require matching verified results on two distinct inputs. Approved checks and supported checks of the final JSON can supply those results. Other eligible script revisions retain static validation and independent diff review. Automatic A/B runs only when enabled. Other applicable checks remain required. |
| `interval_days` | `1` with Reflect, otherwise `7` | Positive integer from the previous regular batch start. A completed turn or accepted evaluation checks the deadline. Full daily Reflect batches allow up to two catch-up batches before the next deadline. |
| `max_candidates_per_batch` | `10` | Positive integer. Shared across new drafts and revisions in the enrolled project or home scope. |
| `harnesses` | `defaults.harnesses` or `{}` | Map of approved runner options. Each runtime entry requires a `model`. For revisions, the skill's own `harnesses` take precedence. |
| `cases` | `{}` | Map from topic IDs to `{ "train": "…", "holdout": "…" }` dataset paths relative to the enrolled scope. Relative fixture paths resolve from that same root, and all fixtures must be within it. Set `"native_artifact": true` on an approved train case to let eligible native report writes or inspections select it without a case tag in the prompt. Up to eight cases can use this path. |

The separate verified-repair path uses `"experience_auto_apply": true` next to
`"evals"` in the approved holdout document of a topic to allow automatic
publication of text hypotheses for its same-named skill. Enable `reflect`,
`auto_apply` and the applicable `create` or `improve` operation. The targeted
evaluation requires a reproducible gain on the independent holdout, preserves
protected checks, and checks natural selection and the native catalog.
This path requires `ab_before_apply: true` and a reproducible gain on the
independent holdout. Ordinary background Reflect lessons do not use
pre-approved topic train/holdout cases.

Before A/B dispatch, every staged candidate passes the same deterministic
preflight: standard skill format, a writable in-scope target with no name
collision, an intact staged snapshot, and a current version/source hash. A
failed preflight leaves a preview with the reason and dispatches zero evaluation
calls. This check is shared by strict A/B and the reflection no-A/B route.

Existing enrollments use their current approval for ordinary task Reflect
after an upgrade. Re-enroll after changing approved datasets, fixtures or
executables. Re-enrollment preserves the journal and schedule. In Hermes,
renew the shared and active profile approvals when the policy changes. When an
existing skill has both per-skill datasets, scheduled
revisions use those datasets. Otherwise, the worker looks for qualifying
verified session cases and protected checks. One verifiable case can support
a draft. `reflect: true` reserves an early attempt for each eligible new lesson,
up to 100 attempts per enrolled scope per rolling 24 hours. Overflow remains
available to the due batch. Scheduled evaluation follows the configured candidate
limit and prioritizes reproducible defects with independent checks. Findings
route first to a proven skill used
in the turn, then to a matching existing skill in scope, then to a new skill
when its name has no collision. Ambiguous attribution and read-only targets
appear as suggestions in preview. A finding without an independent case may
produce a staged text-only draft marked as awaiting checks. Strict automatic
publication requires `auto_apply: true`, approved independent cases, configured
natural-selection checks, and native checks, all against the same frozen
candidate snapshot. With `ab_before_apply: false`, an eligible confirmed rule can
publish as a text-only change. An enrolled skill can also publish new or updated
scripts covered by its explicit `editable` patterns after static checks and
independent LLM review. The same Learning approval applies. The worker keeps ordinary optimization
drafts, protected changes awaiting evaluation, and candidates with automatic
application disabled in preview. An explicit `verify-now` remains available.
An empty batch needs no model calls for drafting. A scheduled worker can
still run a separately approved [benefit judge](#optional-benefit-judge)
or [follow-up comparison](#follow-up-comparisons) within its budget.
[Batch workflow, statuses and reports](learning.md#scheduled-learning)

#### Learning permissions

For managed enrollment, put the following object in
`~/.config/skillcraft/learning-defaults.json`. For an authored policy, put
the same `permissions` member inside `automation` and renew the enrollment
with `enable`. Keep existing harness and case approvals in place.

```json
{
  "permissions": {
    "capture": true,
    "background": true,
    "comparison": false,
    "publication": false
  }
}
```

| Key | Effect on automatic Learning |
|---|---|
| `capture` | False stops intake from sessions and evaluations, including history import. Existing evidence stays in the journal. True permits ordinary task text and result receipts within approved session sources for Reflect, including strict mode. When omitted, this extended retention stays limited to the existing no-A/B Reflect path. |
| `background` | False stops worker dispatch, including scheduled review, `work` and immediate analysis on history import. Capture can continue. |
| `comparison` | False stops automatic A/B and selection experiments. A strict draft then waits for verification. Static evidence review remains available. True still requires `ab_before_apply: true`, eligible data and the existing model approvals. |
| `publication` | False prevents automatic application. True still requires `auto_apply`, current target permissions and all required checks. |

Omitted keys preserve the scope's previous behavior. These switches do not
add sources, skills, providers, cases or editable paths. An explicit source
list, exclusions, pins and linked-target consent still apply. Enabling
comparison alone never authorizes retaining more task content. A separate
owner-directed `verify-now` still has its own approval checks.
With comparison off, a confirmed file check can retain a local hypothesis
without generating or running [selection examples](learning.md#selection-examples-from-session-checks).
Use `status PATH` to see the source of the policy, requested flags, effective
scope limits, task retention and reasons for restrictions. Eligibility can
be narrower for individual targets and Hermes profile journals.

#### Continuous Learning

Use these optional objects inside `automation`. This example shows the automatic
preset. Existing authored policies keep their explicit values and require
`learning.py enable PROJECT` after edits. Activity-based work requires a current
Reflect enrollment. Continuous Learning is on by default for new native and
explicit Reflect enrollments. Check `automation.continuous_learning_approved`
in `learning.py status PROJECT`. This feature allows extra model requests
between chats, including bounded summaries from different sessions.

To turn it off across Codex, OpenCode and Hermes, set the top-level preference
`"continuous_learning": false` in `~/.config/skillcraft/learning-defaults.json`.
This applies to both built-in and authored policies, including home and connected
Hermes scopes. The worker checks the preference again before new model calls.
Ordinary Reflect keeps its existing schedule and permissions. Remove the key to
return to the enrollment default. This boolean is separate from the
`automation.continuous_learning` object below.

Older authored scopes need `learning.py enable PROJECT` to approve the extra
work. Reconfirm any participating Hermes profile as well.
Setting the preference to `true` can opt older native default enrollments into
continuous processing. It cannot grant an authored policy new permissions.
Existing managed enrollments keep their previous periodic interval and
mutation permissions. A native scope first enrolled while the preference was
off does not acquire new mutation permissions when the key is removed.
To adopt the new
settings for an existing scope, author a policy with the desired controls and
approve it with `enable`. An explicit automation policy with Reflect and Improve
inherits periodic Improve when `periodic_review` is omitted.

```json
{
  "after_turn": {
    "enabled": true,
    "tool_iterations": 10,
    "on_correction": true,
    "on_verified_repair": true,
    "on_skill_gap": true
  },
  "scheduler": {
    "enabled": true,
    "idle_minutes": 15,
    "drain_queue": true,
    "retry_transient_errors": true
  },
  "continuous_learning": {
    "semantic_grouping": true,
    "reconsider_on_new_evidence": true,
    "track_reuse_after_patch": true,
    "detect_regressions": true,
    "curator": true,
    "archive_unused_after_days": 90,
    "merge_covered_skills": true,
    "rollback_on_regression": true,
    "optimize_description": true
  },
  "periodic_review": {
    "mode": "improve",
    "adaptive_interval": true,
    "max_skills_per_batch": 10
  }
}
```

- `after_turn` controls immediate review. Count distinct completed tool calls
  in one finished turn. Exclude denied or unavailable operations. Corrections,
  possible repairs, a result check, a skill gap or multiple loaded skills can
  also trigger review. The three `on_*` switches control the corresponding
  signals. Ordinary task comparison uses the no-A/B policy. Disabling early
  review keeps scheduled review available.
- `scheduler.enabled` participates in automatic wake-up after enrollment.
  `idle_minutes` sets the quiet period. The default detached timer requires a
  new event after process loss. An explicitly installed [macOS login job](learning.md#resuming-after-login)
  replaces recurring timers for the same home directory and checks registered
  journals every minute. A deferred scope can get an earlier recheck.
  A client with a separate home and scheduler
  registry keeps its own standard timer.
  Both paths recheck enrollment and use the same worker lock. The scheduled
  worker checks quiet time and the retry deadline again at startup. A new
  message restarts the quiet period. Native completions can still trigger
  work, but cannot bypass a pending scheduled login or service retry.
  With `scheduler.enabled: false`, an automatic worker started by a native
  event or a Project to Home transfer waits in place for competing turns to
  finish. It checks its own approved journal and eligible registered peers.
  This does not register a timer or provide a restart after process loss.
  At startup, a scheduled worker checks its current approval before reading
  the idle clock. A native wake also checks approval before proceeding, even
  when its timer registration is pending. Each check of open prompts uses
  the current permissions for every journal, including the worker's own.
  For an open Codex turn with a matching live reference, this includes
  [checking its native terminal](learning.md#interactive-use-of-a-shared-provider)
  in the same profile. No history import is required.
  An automatic worker also checks enrollment under its worker lock and
  again after opening SQLite, before ordinary journal setup or queue reads.
  This includes workers with the timer disabled. The worker rechecks approval
  before committing schema changes or a checkpoint update. If it loses approval
  during the write, the checkpoint stays pending. Before taking a queued task
  or retrying a saved lesson, the worker checks again after the previous batch,
  after a wait for the batch lock and before each attempt to commit the claim,
  including before retrying a blocked queue read or commit. An unavailable approval leaves
  the previous result intact and the unclaimed work eligible
  for a later approved wake. Forwarding a correction requires approval from
  the project, the owner and any originating Hermes profile. Workers and
  completed turns check these grants when opening the destination, after
  acquiring the write lock and before each attempt to commit. Losing a grant
  interrupts an approved transfer. Both journals roll back, the correction
  stays pending and approved local work can continue.
  Recovery of an interrupted publication can still restore the previous version.
  A connected Hermes profile needs both the shared and profile approvals.
  The worker and idle timer check the original project, profile and state
  directories before opening their lock and log and before starting the process.
  The child checks the same directories and its inherited lock before reading
  any journal. Replacing a directory with a copy at the same path also cancels
  the handoff. A worker that loses the selection during its idle check leaves
  the timing record unchanged so the next eligible wake can retry. Once the
  worker or timer selects a profile journal, the handoff also checks that
  file. If it disappears or another file takes its place, work pauses.
  An active standard timer checks again on its usual idle interval.
  To switch that timer to another existing journal in the same profile,
  repeat `hermes skillcraft enable PATH --auto-import` with that journal
  in place and complete a new turn there. At its next check the timer can
  transfer the lock to a new process for that journal.
  Enrollment can precede the first capture, which can create the journal.
  A Hermes worker started for local task recovery after withdrawal cannot
  run an ordinary batch. Recovery waits when either approval cannot be
  read or a settings file is incomplete. If approval returns, a fresh
  approved wake can resume remaining work. The same rule applies with
  the timer disabled.
  Scheduled recovery checks both the project and the connected profile
  before it can undo an interrupted publication. If either approval
  is unreadable or incomplete, even when the other is missing, the check
  defers. An active idle timer tries again at its usual interval.
  Withdrawing either approval excludes the profile's prompts from competing workers'
  decisions. An approved peer can still delay a worker on the same provider.
  Automatic workers check live interactive demand again before each model
  submission, including the next item, a nested check and a retry. A competing
  request waits without spending an attempt. A temporary failure to read an
  approved journal also pauses admission until the worker can recheck demand.
  A call in progress continues.
  The scheduler normally admits one automatic call per shared provider.
  Comparable local timings can allow a second call or briefly delay a start.
  Codex needs a live prompt and Stop with compatible local clocks.
  Imported transcripts alone cannot establish overlap.
  A recent provider failure or throttling can extend the wait before a retry.
  The wait applies if either request has an unknown provider.
  No latency settings, extra model calls or additional permissions are needed.
  The same checks apply when a project sends a lesson to an enrolled Home
  worker. Before reading a staged task lesson and before committing its
  receipt, the worker checks both the project and Home approvals. If either
  is withdrawn during intake, the uncommitted observation, queue entry and
  receipt roll back together. The next project wake can retry after approval
  is restored. Home checks the current evidence, route and skill version again.
  An automatic wake cannot override an existing manual receipt or a decision
  that the lesson needs review. When a timer is configured, Home acknowledges
  the handoff only after the timer starts and both grants still hold.
  An ordinary Home worker skips unconfirmed transfers, even when it drains
  other queued work. Without a timer, Home runs an already due regular pass
  first, under the same worker lock and budget. Each project wake stays
  retryable until its own queue entry finishes. The shared scheduler can
  resume an outstanding Home handoff after a verified return, even when the
  next regular project batch is days away. A delivery-only worker leaves
  other project queues alone. The normal idle period, permissions and retry
  policy still apply. If the local timer stopped while the project was
  missing, a new turn or an explicit `scheduler-tick` can resume checks.
  With project scheduling disabled, delivery needs another eligible project wake.
  With `drain_queue: false`, the worker
  waits for the competing turn. After a service outage, an allowed retry can
  resume that specific transfer without draining the rest of the queue.
  For registered scheduled workers, status shows `dispatch_state` during a wait.
  See [provider matching and signal limits](learning.md#interactive-use-of-a-shared-provider).
  `drain_queue` continues full batches and eligible retry work.
  `retry_transient_errors` allows up to three optimizer or judge attempts with
  minimum delays of 2 and 8 seconds for transient runner or provider errors. This
  includes confirmed Codex connection failures and stream interruptions.
  Stopping sustained blank output during structured Codex Reflect keeps
  the admitted attempt and does not trigger a retry.
  A generic failed turn, a permission denial or a validation error does
  not authorize a retry. Each retry of an early or automatically replayed
  lesson needs a remaining attempt and current consent.
  An incomplete or mismatched [Reflect receipt](learning.md#recovering-an-interrupted-reflect-call)
  does not authorize another submission, even after a model change.
  [Blocked Reflect results](learning.md#reading-a-blocked-reflect-result)
  show the queue outcome, local attempts and eligibility for reconsideration.
  For a scheduled Reflect item waiting for login before a model call,
  this setting also keeps the original item pending until the next eligible
  check after 15 minutes. Disabling it preserves the normal batch interval.
  A scheduled batch cannot take over an early task suspended by a service
  outage while retries are disabled.
- `semantic_grouping` compares at most 12 eligible task summaries from different
  sessions using one approved, text-only comparison when local topics differ.
  Each comparison uses a single matching skill version or unbound tasks,
  with the applicable project and profile model permissions. Before dispatch,
  including after a wait, the worker rechecks the selected turns, their
  summaries and the current protected examples. An early comparison costs
  an attempt when issued. Withholding it preserves earlier attempts.
  Reflect rechecks the original observations. `reconsider_on_new_evidence` also permits one
  focused retry of a recoverable task suggestion and new comparisons with
  fresh evidence. A distinct answer after a skipped request can reopen
  the comparison under this permission. Replays of the same answer do not
  count as new evidence. A task draft that cites sources but omits all examples
  can use the existing quote retry for one editable local skill or a named
  creation with an empty, fully scanned catalog. The original task group,
  permissions, target and retry budget still apply. No examples are inferred
  locally. An independent verdict of insufficient evidence cannot start
  this retry. For an ordinary task draft naming one eligible local
  skill whose body was omitted, this setting also permits one fresh
  text-only decision using that skill's full instructions. In this lookup
  only, a draft may repeat its single existing match in `name`. The early path
  reserves a separate model attempt for this decision. A transient failure
  ends this additional comparison without another attempt.
  For an unbound task proposing a new skill with no matches, the same
  setting permits [checking the rest of the catalog](learning.md#checking-the-rest-of-the-catalog)
  before staging. Each additional page reserves one attempt from the shared
  rolling limit of 100 in 24 hours. An exhausted budget defers the page.
  Disabling `reconsider_on_new_evidence` prevents both kinds of extra request.
  A proposal with incomplete coverage then stays open for review.
  Independent checks and procedure comparison add usage to the batch report.
- With session capture and an approved automation policy,
  `learning.py status PROJECT` reports [turn coverage](continuous-outcomes.md#turn-capture)
  under `turn_capture`. It includes short turns below the Reflect checkpoint.
  Setting `track_reuse_after_patch` to `false` or disabling continuous learning
  in the owner preferences pauses new outcome records. Turning off background
  work leaves permitted local capture active. No comparison permission is
  implied by a recorded result.
  With `detect_regressions` enabled, [problem history](continuous-outcomes.md#problem-history)
  uses the same local evidence. Approved workers record changes in the Learning
  journal. Reading status only projects the current evidence.
  When Reflect and improvement are approved, one existing queue item can
  carry a confirmed problem. It shares the normal attempt budget. Check
  `problem_history.problems[].improve` for its state or reason for waiting.
  The status and periodic report share a [problem overview](continuous-outcomes.md#following-a-repair)
  and a separate list of waits. These read existing evidence without
  changing the policy or starting an evaluation.
  After a verified publication, [repair history](continuous-outcomes.md#checking-a-published-repair)
  records independent reuse in `problem_history.problems[].repair` and the
  periodic report. A repeat on new evidence uses the existing rolling attempt
  budget, including when a scheduled job or a strict periodic review runs first.
  Detection alone cannot authorize a draft, comparison or installation.
  The same controls govern [selection diagnostics](continuous-outcomes.md#selection-diagnostics).
  They run locally when you request status, even with A/B disabled. No model or
  additional configuration is needed.
- The same capture and reuse controls govern [request timing](continuous-outcomes.md#request-timing).
  Read `request_timing` in the status report to compare interactive and
  background observations. The worker rechecks consent while saving background
  samples, including after a database lock wait. If consent changes or cannot
  be verified, the worker discards the unfinished measurement and its input
  links. The completed call still counts toward the budget. The report
  introduces no latency thresholds or additional calls.
- See [version outcomes and Curator](continuous-outcomes.md) for reuse, risk,
  rollback, archive, and maintenance controls. The numeric thresholds in
  the first three objects are positive integers. Set the archive age to `null`
  or the corresponding automatic controls to `false` to opt out. The
  `optimize_description` switch allows [periodic description improvement](learning.md#learning-when-to-select-a-skill)
  with Reflect and improve mode. Automatic selection tests and Curator consolidation A/B run only with
  `ab_before_apply: true`. Automatic archival also requires the existing
  capture, background, comparison and publication grants, observed use of a
  checked replacement and no unresolved problem on either version. Curator
  checks the retained native catalog entry after the move. With missing
  observation or approval, enabled Curator can still report recommendations.
  Authored policies that omit these fields
  keep automatic archive, consolidation, rollback and description optimization disabled.
- Use [linked publication](linked-publication.md) to prepare a reviewed
  external patch or to authorize a specific linked source independently.
  `learning.py rollback PROJECT --linked LESSON_ID` reverses an eligible
  linked Reflect publication.

### Follow-up comparisons

To allow comparison of future tasks on an already approved strict Learning
scope, set `"followup_comparisons": true` inside `automation` and run
`learning.py enable PROJECT` again. Leave it out to keep the current policy.
This permission covers a redacted task, approved versions of its instructions
and text-only answers for blind grading on the approved model route. The
ceiling per journal over a rolling 24 hours is **four model calls and 512,000
input bytes**. It limits work, not the provider's bill. The optional benefit
judge has its own purpose and budget.

The scope must allow sessions, reuse tracking, Reflect, background work and
comparison with `ab_before_apply: true`. The setting never enables full task
retention, tools or publication. Remove the setting or set it to `false`
and re-enable to withdraw. A new approval starts a new window, even for
the same settings. The automatic preset remains unchanged.

After the [publication boundary](continuous-outcomes.md#follow-up-window),
Learning can set aside a self-contained text task from a new session.
Selection uses the existing redacted excerpts in the journal. It requires
no new retention setting and makes no model calls. Hermes needs automatic
import and approval in the project and the original profile.

An eligible scheduled pass can then start one
[blind comparison](continuous-outcomes.md#blind-comparisons). It uses the
approved `model` for all solutions and `judge_model` for grading. If the
route omits `judge_model`, the grader uses `model` in a separate session.
Hermes also needs a single confirmed responding model per call. The
[comparison report](continuous-outcomes.md#blind-comparisons) separates
changes in the actual solver or grader without any additional setting.
A new skill needs three calls. A revision needs four. The scheduler
reserves them together. Each prompt is limited to 128,000 UTF-8 bytes.
The byte limit covers prompt text, excluding transport and client overhead.
No enrolled setting needs to change to keep comparisons off.

The [choice report](continuous-outcomes.md#choosing-an-outcome) uses the
same permission and the existing results. Reading it makes no model calls.
To check independence it can reread selected requests in their approved
Hermes profiles. Unverifiable inputs prevent a recommendation.
It cannot change the skill or authorize a rollback.

### Optional benefit judge

The [current estimate](continuous-outcomes.md#current-assessment) uses local
evidence by default. To allow extra model calls on completed tasks, add this
object inside an authored `automation` policy and re-run `enable` for the
affected scope. These example limits are per journal over a rolling 24 hours.

```json
{
  "benefit_judge": {
    "enabled": true,
    "max_calls_24h": 3,
    "max_input_bytes_24h": 64000
  }
}
```

Both limits must be positive integers when enabled. Each judge job reserves
one runner attempt and the UTF-8 bytes of its assessment prompt. A runner
can send several provider requests. The byte limit excludes the runner's
system instructions, transport overhead and generated output. These limits
cannot guarantee a provider charge or token cap. Inspect
`current_assessment.judge` for measured usage and missing data.
Reservations remain active through admission waits. The rolling charge
starts at completion or when a later worker recovers an interrupted job.
Proven unissued preflights release the reservation.

The worker skips prompts larger than 128,000 UTF-8 bytes before queuing,
regardless of the budget. For a queued prompt that exceeds the entire
approved byte limit, it records `over_input_limit` without a charge
and continues with shorter jobs.
An approved increase can make that prompt eligible. Temporary exhaustion
of either rolling allowance pauses the queue with `budget_exhausted`.
A timeout or transient failure can retry on a later
scheduled pass within budget when `scheduler.retry_transient_errors` allows it.

The worker requires continuous Learning, session and full task capture,
reuse tracking, background work, Reflect, and an approved model for that
client. It uses the skill's harness settings first, then the automation
harnesses, choosing `judge_model` or `model` for the matching harness.
Every skill in a shared delivery must permit the same route.
The [Codex runner](codex-runner.md#evaluation-and-evidence) requires
confirmation of an isolated thread before submitting the task.
The Hermes profile worker requires macOS, `ab_before_apply: false`, an
enrolled auto-importing profile and matching project approval.
A Hermes profile and the shared project have separate
budgets. The shared journal never dispatches on a mirrored turn.

Only a scheduled background worker with a native dispatch channel can
start a judgment. Running `work` manually skips this step even when a batch
is due. An empty scheduled Hermes scan can assess a completed task even
when there is no draft. An early wake for a pair of tasks cannot. The
worker rechecks enrollment after collecting evidence, before native
submission and before saving a decision.

The judge can receive the redacted request, the delivered answer, the
exact read version of the local SKILL.md and categorical action and check
records. For one successful data action with one reported measurement,
the worker can add a local `measurement_in_answer` flag. It looks for the
numeric literal in the redacted answer. The flag adds no tool values or raw
output. A match can belong to another label, and formatting or unit changes
can obscure a match. The flag alone cannot certify or reject the answer.
Only eligible retained work is considered. Unavailable snapshots,
linked sources and protected examples are skipped. The check covers quoted
expectations and structured answers, including reordered keys and rows.
The worker skips a JSON string containing a masking marker, whether the
original value was literal or escaped. It also skips JSON text that needs
more redaction after decoding escapes. Approximate text matches can
withhold an unrelated example. The judge cannot call tools, run the task
again or approve changes. Enabling this judge never
enables A/B. Remove the object or set `enabled` to `false` and re-enable to
stop new requests. A prior decision counts only while the retained evidence
matches the exact text that was judged. If masking changes that text, the
charge and decision stay in the journal but the estimate excludes the
decision. The same applies if a previously used measurement flag can no
longer be reproduced. Existing approvals grant no new calls on upgrade.

Before enabling the judge on OpenCode, check the server's history policy.
The [OpenCode runner](opencode-runner.md) archives the judge session.
The server can retain the prompt, including the redacted exchange and
the skill instructions, and the judge's reply. Removing the temporary
files used for assessment does not delete the server session.

### Periodic review

Add an optional `periodic_review` object inside `automation` and re-run `enable`
to approve the changed policy. Set `enabled: false` to disable periodic review.
With Reflect and Improve enabled, omitting the object inherits Improve with
`adaptive_interval: true` and a limit of 10 skills. `include_existing` defaults
to `true`. Set it to `false` to exclude new manually created targets. Managed
owner preferences accept `periodic_review.enabled` and `periodic_review.include_existing`.
An object containing only these switches retains the inherited Improve schedule
when both Reflect and Improve are enabled.

```json
{
  "periodic_review": {
    "mode": "audit",
    "interval_days": 7,
    "max_skills_per_batch": 3,
    "harnesses": {"codex": {"model": "MODEL#EFFORT"}}
  }
}
```

This fragment is added inside the `automation` object.
`mode` defaults to `audit` and can be set to `improve`. The positive integers
`interval_days` and `max_skills_per_batch` default to 7 and 3 in authored
policies. The automatic preset uses `improve`, enables `adaptive_interval`,
and reviews up to 10 skills per batch. With `adaptive_interval: true`, an
omitted interval resolves to 1 day for `improve` with `ab_before_apply: false`
and 7 days otherwise. An explicit interval takes precedence. An interval change
takes effect when the next scheduled review finishes.
`harnesses` uses the existing runtime settings and inherits `automation.harnesses`
when omitted. An optional `optimizer` selects a separate route with `harness`,
`model`, and the matching profile fields: `codex_home` for Codex, `server` for
OpenCode, or `home` and `python` for Hermes. For an on-prem route, use a configured
provider in the OpenCode server or a supported local endpoint in the Hermes profile.
See [periodic review](learning.md#periodic-review) for datasets, gates and reports.
If approval becomes unavailable during automatic selection, the next eligible
wake resumes the open review. Its deadline stays unchanged until completion.
Approving different inputs closes the old selection as `stale_inputs`.
The next scheduled or forced review selects pending work again.
Automatic A/B, including periodic audit, post-publication review, selection,
description and Curator consolidation, runs only when `ab_before_apply: true`.
Reading [saved publication comparisons](continuous-outcomes.md#publication-comparisons)
and `follow_up` in `status` uses local records. It makes no model calls and
does not grant permission to run a comparison, publish or roll back.
When A/B is required for automatic publication and disabled, the candidate
remains a draft. Ordinary Reflect checks continue without A/B.

### Per-skill settings

When the owner approves a Learning policy, the built-in editable list is
`SKILL.md`, `references/*`, `assets/*`, `scripts/*`, and `agents/*`.
A per-skill list overrides the entire inherited list. In `selection: all`,
`defaults.editable` overrides the built-in list for skills without their own
setting. Use `[]` to prevent edits. Older approvals retain their existing
script-publishing permissions until the policy is approved again.

Use these settings in a `skills` entry or in `defaults`, except `source`, which
belongs in `skills` only.

| Field | Values and default | Notes |
|---|---|---|
| `source` | Required for explicit selection. Project-relative directory | Must contain that ID's `SKILL.md`. Explicit sources cannot use symlinks or paths outside the configured root. With `selection: all`, a pin may name a discovered symlink only when its target is under an approved `linked_skill_roots` directory. |
| `train`, `holdout` | Optional pair. Both required for checkpoint-based model revision. | JSON datasets relative to the enrolled scope. They must be distinct in case IDs, prompts and paraphrase groups. Holdout files must stay outside deployable skill resources. With `defaults` and `selection: all`, `{skill}` is replaced by the discovered ID. |
| `harnesses` | Object with one or more of `codex`, `opencode`, `hermes` | Each configured runtime requires `model`. See model syntax below. |
| `harnesses.<runtime>.model` | Required when that runtime is configured | Codex `MODEL[#EFFORT]`. OpenCode `provider/model[#variant]`. Hermes `provider:model`. |
| `harnesses.<runtime>.optimizer_model` | Optional | Runtime-specific optimizer model, same syntax as `model`. |
| `harnesses.<runtime>.judge_model` | Optional | Independent grader. Needed when quality expectations are not fully covered by deterministic checks. |
| `harnesses.codex.codex_home` | Optional absolute path | Selects a Codex profile for background runs. |
| `harnesses.codex.binary` | Optional absolute path | Pins a Codex executable/package. Re-run `enable` after changing it. |
| `harnesses.opencode.server` | Optional endpoint URL | Selects an OpenCode server for background runs. |
| `harnesses.hermes.home` | Optional absolute path | Selects a Hermes profile. |
| `harnesses.hermes.python` | Optional absolute Python path | Native hook runs reuse the active Hermes interpreter. Set this for manual workers invoked through a shell-wrapper installation. Use an interpreter from a trusted local installation. |
| `optimizer` | Optional object: `{"harness":"hermes","model":"provider:model","home":"/absolute/profile"}` | Explicit cross-runtime optimizer. Only `hermes` is accepted here. `home` is optional. |
| `auto_apply` | Boolean. Default false | Controls publication in the checkpoint workflow. For scheduled work use `automation.auto_apply`. Linked sources default to false. |
| `protect_from_archive` | Boolean. Default `false` | `true` blocks Curator from archiving this skill, including when a broader skill covers its procedure. A protected skill can still receive Learning updates and serve as the retained replacement. |
| `linked_publication` | Object per linked skill | See [linked publication](linked-publication.md) for exact target, mode and patch root. |
| `editable` | List of skill-relative globs. Default `SKILL.md`, `references/*`, `assets/*`, `scripts/*`, `agents/*` | Limits files an optimizer may change. Automatic static script publication requires approved effective patterns covering each changed path. |
| `tests` | List of argv arrays. Default `[]` | Owner-approved commands for isolated tests during explicit apply of an executable change. |
| `repeats` | Positive integer. Default `3` | Number of repeated quality runs per candidate. |
| `timeout` | Positive number of seconds. Default `180` | Per-run limit. |

Checkpoint-based model revision requires both `train` and `holdout` plus
at least one configured harness and model. If `optimizer` is omitted, the
first configured harness supplies the optimizer by default.

Executable changes require owner-provided `tests`. On macOS, SkillCraft runs
them locally with `/usr/bin/sandbox-exec` and ignores `SKILLCRAFT_TEST_IMAGE`.
Each command runs in one process. List independent commands separately in `tests`.
See [Learning](learning.md) for runtime and path requirements. Other platforms
require an existing local Docker or Podman image named by `SKILLCRAFT_TEST_IMAGE`.
SkillCraft never downloads an image or runs tests without isolation.

This configuration supplies model and dataset defaults for discovered skills.

```json
{
  "schema_version": 1,
  "enabled": true,
  "selection": "all",
  "defaults": {
    "train": "evals/{skill}/train.json",
    "holdout": "evals/{skill}/holdout.json",
    "harnesses": {"codex": {"model": "MODEL#EFFORT"}},
    "repeats": 3
  },
  "skills": {"example-skill": {"source": ".agents/skills/example-skill"}},
  "exclude": ["another-skill"]
}
```

`enable` approves the current configuration and, for model-based work, dataset,
fixture and configured Codex executable identities. Re-enable after changing
these inputs. Run `"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" --help` for the
public learning commands. Common setup.

```sh
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" enable "$PWD"
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" status "$PWD"
```

For Hermes profile enrollment, use `hermes skillcraft enable PROJECT` and
`hermes skillcraft status PROJECT`. `--auto-import` opts that profile into
forwarding completed feedback to the shared journal. For explicit enrollment,
`status` suggests repairing only the approvals that need attention. Restoring
shared approval alone keeps the profile's import setting. See
[Local Hermes chats](learning.md#local-hermes-chats).
`learning.py enable` also accepts `--preview-linked-roots` or repeated
`--approve-linked-root ABSOLUTE_ROOT` together with
`--linked-roots-preview-sha256 DIGEST`. Preview mode and approval mode are
mutually exclusive.

Inferred task lessons use current enrollment and `ab_before_apply: false`.
SkillCraft rechecks native results, skill versions and tool events at publication.
A supported JSON transformation recomputed on the original input can support
one narrowly scoped local SKILL.md change after independent diff review.
Claims of repeated success, ordinary script and reference changes, and
native-result transfers to Home still require independent inputs.
An isolated repair of a verified input-to-output check can also produce a
[private hypothesis](learning.md#discovering-hypotheses-from-verified-repairs).
For a fixed expected value, Learning records the missing independent check
locally without a model call or candidate.
See [scheduled Learning](learning.md#scheduled-learning)
for the supported operations and draft-only evidence. Explicit teaching keeps
its own publication rules.

For a new scope, `learning.py enable PATH --harness HARNESS --model MODEL`
creates the automatic Learning policy. `HARNESS` is `codex`, `opencode`, or
`hermes`. The generated policy uses
`selection: all`, enables `create`, `improve`, `reflect`, and `auto_apply`, sets
`ab_before_apply: false`, and defaults to a one-day interval and up to ten candidates per batch. If a
policy already exists, edit it explicitly and run plain `enable PATH` to approve
the new settings. Set `ab_before_apply: false` explicitly when writing
`selection: all` by hand to match the automatic preset.

Codex CLI, OpenCode V2, and Hermes use the same policy schema, publication
checks and scheduling rules. Each runtime captures evidence from completed
turns through native events.

Per-harness profile values in `harnesses` take precedence over their matching
process environment settings for background runs. The Codex `binary` option
selects the executable. `codex_home`, OpenCode `server`, and Hermes `home`
select the respective runtime profile or endpoint.

### Hermes Learning cycle

The Hermes profile journals events from completed local chat turns. Version-bound
feedback requires a verified skill read.
Use `--auto-import` or `learning.py import-hermes` to forward that evidence to
the shared Learning worker after enabling shared Learning for the same scope.
When separately enrolled profiles reuse the same native message IDs, the
importer also checks the skill version, case and retained correction text.
A replay or a copy of the same exchange adds no second correction. Distinct
corrections keep separate receipts, including case-sensitive instructions.
For a matching approved session receipt, Reflect and periodic review use
the same sanitized correction (up to 1,200 characters), including the holdout
check. Only the 700-character preview is stored in the observation. The rest
is read in memory from the approved journal receipt. When a version-bound
reply reaches the preview limit without a matching receipt, it stays in the
profile for a later sync. This avoids queuing a partial copy or exposing
an unchecked example. Standalone rules can still use their preview.
Differences beyond the retained text cannot be distinguished.
Existing receipts and their processing status stay in place.
With current project and profile enrollment and `ab_before_apply: false`,
completed local tasks also wake scheduled Reflect in the active profile.
Ordinary task evidence stays in that profile and model settings must be
approved in both scopes. The existing `auto_apply` rules govern publication.
For Hermes A/B quality runs, set `harnesses.hermes.model` and supply
deterministic file checks for all expectations. See
[Local Hermes chats](learning.md#local-hermes-chats).

## Runner settings

| Setting | Applies to | Default / accepted values |
|---|---|---|
| `--harness` | Evaluation, optimization and comparison commands | Autodetected when exactly one native harness signal is present. Explicit choices are `codex`, `chatgpt` (Codex alias), `opencode`, and `hermes`. |
| `--model` | Runtime commands | Required. Syntax depends on harness: Codex `MODEL[#EFFORT]`, OpenCode `provider/model[#variant]`, Hermes `provider:model`. |
| `--profile FILE` | OpenCode evaluation, grading, comparison, optimization. Not Codex or Hermes | Optional JSON permissions profile. Custom profiles are recorded as uncontrolled. Codex and Hermes use their built-in bounded profiles. |
| `--judge-profile FILE` | Quality / loop | Optional separate grading profile. |
| `--optimizer-profile FILE` | Optimization loop | Optional separate optimizer profile. |

Codex sets `CODEX_THREAD_ID`. OpenCode sets `OPENCODE=1` and
`OPENCODE_SESSION_ID`. Hermes advertises `AI_AGENT=hermes-agent` and
`HERMES_AGENT=true`. A profile path by itself does not identify the calling
harness. Use `--harness` when a launcher supplies no signals or multiple harnesses do.

OpenCode profile keys are `name` (string, default `custom`),
`inherit_bounded_files` (boolean, default false for a supplied profile),
`permissions` (array of `{action, resource, effect}` where effect is `allow`,
`deny`, or `ask`. Default `[]`), `steps` (integer 1–200, default 16),
`allow_delegation` (boolean, default false), and `cli_tools` (default `[]`).
Each `cli_tools` item has `id`, `executable` (existing absolute executable
path), and `environment` (string-to-string map of non-secret settings). The
environment may use `{state}` and `{project}`. It cannot override `HOME` or
`PATH` or contain credentials. With no custom profile SkillCraft uses bounded
file rules. When inheritance is true,
those defaults are followed by the supplied permission rules. Otherwise the
supplied list replaces them. Profile permissions do not provide OS isolation.
See [OpenCode profile behavior](opencode-runner.md#profile-options) for rule
details. Custom `--profile`, `--judge-profile`, or `--optimizer-profile` settings
are supported only with OpenCode. Codex and Hermes reject them.

## Harness capabilities

| Workflow | Codex CLI / local ChatGPT Codex | OpenCode v2 | Hermes Agent |
| --- | --- | --- | --- |
| Skill quality A/B | Yes | Yes | macOS, deterministic file checks |
| Prompt A/B | Yes | Yes | macOS, deterministic file checks |
| Natural trigger evaluation and trigger-based optimization loop | Yes | Yes | macOS, native skill loading |
| Schema-checked description proposal with `improve_description.py` | Yes | Yes | Yes, with the configured Hermes runner |
| Model-judged grading and blind comparison | Yes | Yes | Unavailable |
| [Assessment of delivered work](#optional-benefit-judge) | Opt-in | Opt-in | Opt-in on macOS with a connected no-A/B profile |

Controlled Codex comparisons use an isolated profile with web search, apps and
plugins disabled. The runner checks the effective feature flags and MCP server
list before evaluating a task. It makes descriptions visible to compare the
actual wording. [Automatic description learning](learning.md#learning-when-to-select-a-skill)
also checks the selected Codex client's `omit_skill_descriptions` setting and
does not edit the profile.

On both Codex clients, [text-only Learning requests](codex-runner.md)
require an App Server that confirms `isolatedDynamicTools` before the first
turn. If this check fails, update the selected Codex client. No extra
setting is required. File-based evaluation keeps its usual permissions.

Deterministic grading of an existing artifact can also run locally without a
judge model. For Learning in Hermes, see the
[profile enrollment and shared worker workflow](#hermes-learning-cycle).

## Environment

| Variable | Purpose |
|---|---|
| `SKILLCRAFT` | Absolute SkillCraft skill directory used by examples and commands. |
| `SKILLCRAFT_VENV` | Absolute Python virtual environment directory for setup and the Codex and OpenCode collectors. Keep it writable and outside the skill directory. The setup default is `${XDG_DATA_HOME:-$HOME/.local/share}/skillcraft/venv`. Hermes callbacks use the active Hermes interpreter. |
| `SKILLCRAFT_SERVER` | Explicit OpenCode server endpoint. Otherwise discover the local server. |
| `SKILLCRAFT_HEADERS` | Optional JSON object of HTTP headers for an explicit OpenCode server. Treat as secret. Do not put it in config or experiment files. |
| `SKILLCRAFT_OPENCODE_BINARY` | Optional absolute path to a trusted local OpenCode v2 CLI for publication catalog checks. SkillCraft also checks `PATH` and the macOS desktop bundle. |
| `SKILLCRAFT_TEMP` | Temporary execution parent. Otherwise the system temporary directory is used. |
| `SKILLCRAFT_CODEX_HOME` | Codex profile home for file-backed authentication. |
| `SKILLCRAFT_CODEX` | Optional Codex executable override. Normally leave unset when using `PATH` discovery. |
| `CODEX_API_KEY` | Alternative Codex runner authentication via the process environment. |
| `SKILLCRAFT_HERMES_HOME` | Hermes profile home. Takes precedence over `HERMES_HOME`, then `~/.hermes`. |
| `SKILLCRAFT_HERMES_BIN` | Optional local Hermes CLI executable. Defaults to `hermes` on `PATH`. |
| `SKILLCRAFT_HERMES_PYTHON` | Optional Python executable from a trusted Hermes installation for native catalog checks. Useful if the Hermes launcher is a shell wrapper. Learning workers set it from `harnesses.hermes.python` when configured. |
| `SKILLCRAFT_TEST_IMAGE` | Ignored on macOS. Elsewhere, names the existing local Docker or Podman image for executable changes. No default. |

## Python runtime

The plugin ships one line in `plugins/skillcraft/.env`,
`SKILLCRAFT_MIN_PYTHON=3.14.0`. OpenCode reads the packaged value as data.
CI selects that exact Python version and checks it against the standalone
skill's `scripts/python_runtime.py`. Codex and Hermes check that their packaged
file matches the standalone copy before running Learning. If the file is missing
or inconsistent, reinstall the plugin. Project files and shell variables cannot
override this minimum. A 3.14.0 release candidate is below the minimum.

Set `SKILLCRAFT_VENV` in the process that starts Codex or OpenCode.
An explicit value selects only its `bin/python`. An empty or relative path,
a missing executable or a failed check pauses Learning. Without this setting,
the collectors select Python as follows.

- Codex uses the first compatible Python in the legacy skill-local `.venv`,
  the data-directory environment, the standard home data environment, or
  the interpreter that started the hook. An older launcher can start a
  compatible environment. If the client cannot start `python3` at all,
  the hook cannot send a notice.
  Codex checks Python on each new session and prompt, at Stop and before
  any skill read checkpoint. Within an accepted turn it can reuse the
  prompt's check of a direct CPython executable for local request IDs and
  ordinary tool results when it can track the Python library and standard
  library location. On macOS this includes the framework's Python.app
  executable when present. Other layouts, untracked dependencies and
  wrappers get a full version check. If optional inspection times out, the hook
  retries the version check alone on the same interpreter.
  The hook still checks the packaged minimum and selection order.
  A changed path, executable, Python library or virtual environment
  configuration requires a fresh check. If the selected files change during
  that check, Learning skips the event. A later prompt retries the check.
  The saved fingerprint cannot authorize a Python process.
- OpenCode selects the data-directory environment if its Python exists.
  Otherwise it uses `PYTHON` or `python3`. Use an absolute executable path
  or a command name found in an absolute directory on `PATH`. If the selected
  Python is too old, replace that environment or select a compatible one.
- Hermes checks its active interpreter. Update the Hermes environment itself.
  The macOS scheduler also checks its own trusted Python before installation.

An eligible primary prompt can carry a request to tell the user why Learning
paused and how to restore it. Codex uses `UserPromptSubmit` additional context.
OpenCode V2 uses the primary request's system context. Hermes uses
`pre_llm_call` context on local surfaces. Hermes 1.0.4 drops this context for
plain text in `codex_app_server` mode. Background events have no user-facing
reply. The model determines what the user sees.

Collectors suppress a repeated notice for the same failure in a session
when state is available. A new failure after recovery can trigger another
notice. Restart the client after changing its environment. Verify the selected
Python with the command above and try another turn.

## Credentials and service discovery

Keep credentials in the authorized runtime profile or process environment.
OpenCode model runs use the configured or discovered service. Publication
catalog checks use a disposable local v2 service with an empty profile and
disabled external plugins. They verify discovery of `.agents/skills` and
`.opencode/skills` and match the installed package path and hash. These checks
require a local CLI even when model runs use a remote service. Hermes file A/B
runs require macOS.

Native publication probes reject runtimes in enrolled projects and paths whose
owner or mode permits untrusted writes. The check treats macOS administrators
as trusted so standard desktop and Homebrew installations can be used.

## Evaluation and optimization CLI

Run commands with the SkillCraft virtualenv's Python. Use `--help` on a script
for the full current option list.

| Script | Required inputs | Main options |
|---|---|---|
| `learning.py enable` | Project or home root | Linked-root preview/approval flags described above. For Hermes forwarding use `hermes skillcraft enable PROJECT --auto-import` after shared enrollment. |
| `learning.py stage` | Project path and draft folder | Use `--source PATH` for an existing skill. |
| `learning.py verify-now` | Project path, candidate ID, `--evals`, `--model` | Takes `--harness codex\|opencode\|hermes`, `--judge-model`, `--workspace`, `--repeats`, and `--timeout`. Returns A/B evidence. |
| `learning.py verify-artifact` | Project path, then either harness, session and turn IDs or `--topic TOPIC --case CASE_ID [--inspect before\|after]` | Verifies local outputs against an approved train case. The standalone form stores proof without a session or installed version. With `--inspect`, it reports the local artifact state without writing proof. |
| `learning.py apply` | Project path and candidate ID | Explicit owner publication. Undo with `rollback PROJECT --candidate ID`. |
| `learning.py rollback` | Project path and either a numeric revision ID or `--candidate ID` | Revert a Learning revision or undo an applied staged candidate, including removal of a newly published skill if its snapshot still matches. |
| `learning.py import-hermes` | Project path and `--from-profile` | Imports verified feedback from the specified Hermes profile into shared Learning. |
| `learning.py recover-codex` | Approved Desktop project, `--transcript`, `--session` and 1–128 distinct `--turn` values | Preview missing text pairs or add `--save` for a fully eligible selection. Use the project that owned the selected turns. For moved or voice-origin threads, only verified typed composer requests qualify. See [Desktop recovery](learning.md#automatic-enrollment-and-curation). |
| `learning.py import-history` | Exact enrolled scope and one or more `--session` IDs | Select local Codex, OpenCode V2 or Hermes history with `--source` and `--profile`. Repeat `--turn` to select completed turns. `--preview` counts locally, `--run` processes the selected queue and `--reflect-repeated` compares 2–12 selected turns. See [source profiles and privacy](learning.md#historical-dialogues) and the [unattended JSON contract](learning.md#unattended-history-import) for `--json` and exit codes. Saved excerpts can expose undetected secrets to the configured LLM provider. |
| `learning.py ingest` | Evaluation workspace | `--project` selects the Learning scope. `--feedback` imports reviewed feedback. `--selection` selects the grading attempt and requires `--feedback`. |
| `learning.py status` or `preview` | Project path | Inspect version-bound evidence, eligibility, and the next action. `status` also shows revision history and suggests recovery for an approved Home with a missing scheduler registration. |
| `learning.py repair-exchanges` | Enrolled project path | Archives verified exchange copies from previous releases outside the native skill catalog. Reports unverified matches. |
| `learning.py work` | Project path | Checks the due time in scheduled mode. In the checkpoint workflow, `--retry-blocked` queues validation of a saved proposal. |
| `learning.py scheduler-tick` | None | Inspect registered scopes once. A missing project reports `project_missing`, then `project_suspended`, with the next check in `next_due_at`. A directory link loop or a file in place of a project or profile parent gives `scope_or_journal_invalid` and preserves any existing retry deadline. `--dry-run` leaves journals, locks and the registry untouched and never starts a worker. |
| `learning.py confirm-project PROJECT` | None | Verify that the original canonical path still holds the same project before reconnecting its journal. Required for older project enrollments without a saved directory identity and for restored copies. Add `--hermes-home PROFILE` before the command to reconnect a Hermes journal separately. Normal permission checks still apply. |
| `learning.py scheduler-agent` | `install`, `status` or `remove` | Switch to autonomous mode, inspect the optional macOS job, or return to the standard timer. The first trusted plugin launch offers the choice once per user. Status checks registration, runtime integrity and recent successful execution. Compare the package and active versions under `refresh` and follow `refresh.reason` when present. For a verified job, `opencode.available` reports local runner readiness separately. Only OpenCode needs Node.js 22+. [Lifecycle and recovery](learning.md#resuming-after-login). |
| `learning.py work` | Project path | `--retry-lesson ID` reconsiders one saved ordinary task suggestion with status `needs_review`. Supply the original 64-character lesson ID. Requires current task evidence, the same approved scope and `ab_before_apply: false`. Cannot combine with a profile hook or other work modes. Repeating a completed retry returns `already_reflected`. |
| `learning.py work` | Project path | `--reflect-topic TOPIC` reviews one pending lesson immediately without advancing the scheduled due time. It shares the same [repair](continuous-outcomes.md#from-a-confirmed-problem-to-a-repair) as scheduled work on that problem. It can publish through the checked path or the owner-approved hypothesis evaluation. Other strict-policy drafts await scheduled A/B. `status` lists topics. |
| `learning.py curate` | Project path | Report current skills, pins, and archive eligibility for the selected scope. |
| `learning.py pin`, `unpin` | Scope root and exact skill ID | `pin` takes `--source PATH`. It protects that local package against automatic revisions, regression rollback and archival. `unpin` removes this protection. The `source` setting alone only selects a path. |
| `learning.py archive` | Project path, exact skill ID and `--source PATH` | Explicitly archive an unpinned SkillCraft-created package already applied in an eligible local skill root. |
| `learning.py restore` | Project path and archive ID | Restore an explicitly archived skill. |
| `run_quality_eval.py` | `--evals`, `--workspace`, `--model`, and either `--skill` or both `--instruction-a` and `--instruction-b` | Paired quality runs. `--repeats` (3), `--workers` (1), `--judge-model`, `--judge-profile`, repeated `--pilot-case` (defaults to first case), `--previous` (skill mode), `--stop-threshold` (2), `--json`, `--timeout` (180), `--profile`, `--harness`. |
| `run_eval.py` | `--skill`, `--evals`, `--workspace`, `--model` | Trigger runs. `--repeats` (3), `--workers` (1), optional independent `--judge-model` and `--judge-profile`, `--timeout` (180), `--profile`, `--harness`. |
| `run_loop.py` | `--skill`, `--evals` (trigger set), `--quality-evals`, `--workspace`, `--model`, `--optimizer-model` | Trigger-based description optimization plus quality regression with Codex or OpenCode. Optional `--judge-model`, `--profile`, `--judge-profile`, `--optimizer-profile`, `--iterations` (3), `--repeats` (3), `--workers` (1), `--timeout` (180), `--seed` (42), `--harness`. |
| `improve_description.py` | `--skill`, `--training-results`, `--output`, `--model` | Training-only description proposal with Codex, OpenCode, or Hermes. Optional `--history`, `--profile`, `--timeout` (180), `--harness`. |
| `compare.py` | `--left`, `--right`, `--output`, `--model` | Blind comparison. Optional `--analyzer-model`, `--profile`, `--seed` (42), `--timeout` (180), `--harness`. |
| `grade.py` | Run directory positional argument | Optional `--judge-model`, `--profile`, `--output`, `--rubric`, `--timeout` (180), `--harness`. |
| `generate_review.py` | Evaluation workspace | `--port` (0 chooses a free port), `--no-browser`, `--static` (HTML output), `--import-feedback`, `--selection`, `--feedback-output`, `--skill-name`, `--previous-workspace`, `--benchmark`. |
| `package_skill.py` | Skill directory positional argument | Packaging requires repeated `--run [HARNESS=]PATH` for accepted runs. Optional output directory, `--verification-dir`, `--openai-plugin-version`. |
| `quick_validate.py` | Skill directory positional argument | `--json`, `--lint`. The default checks Agent Skills format. Authoring lint accepts an optional top-level `short_description` as a YAML string with 1–200 Unicode code points after trimming leading and trailing Unicode whitespace. |

See [prompt A/B](prompt-ab-evaluation.md) for instruction placement and pair accounting.
Review feedback and benchmark data default to `feedback.json` and
`benchmark.json` in the workspace. A review with `--selection` requires
`--static` or `--feedback-output` outside that workspace. Importing feedback
with a selection requires `--feedback-output`.

Quality cases use an ID and prompt, with expected output, expectations and
optional deterministic checks.

```json
{"evals": [{"id": "case-1", "prompt": "Normalize this example.", "expected_output": "A concise result.", "expectations": ["The result preserves the amount."], "checks": [{"text": "The result preserves the amount.", "type": "contains", "file": "summary.txt", "value": "amount"}]}]}
```

See [Quality evals](schemas.md#quality-evals) for accepted fields and check
types. Trigger cases use `id`, `prompt`,
`should_trigger`, and optional `group` for paraphrases.

```json
{"evals": [{"id": "positive-1", "prompt": "Process this example.", "should_trigger": true, "group": "example-family"}]}
```

See [Trigger evals](schemas.md#trigger-evals) for accepted legacy forms, split
requirements and duplicate handling. Optimization requires enough independent
paraphrase groups to keep train, validation and (where possible) final test
separate. Quality regression uses its own dataset and grader settings.
