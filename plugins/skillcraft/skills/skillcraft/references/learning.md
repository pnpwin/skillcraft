# Learn from verified skill use

For a compact field/default and precedence table, see the
[configuration reference](configuration.md#learning-configuration).

## Automatic Learning after activation

A user-installed SkillCraft plugin activates Learning in a new project or at
home on the first ordinary session turn when the installed adapter supports
automatic enrollment. Codex requires normal hook trust. A standalone skill
and existing enrollment policies continue to use explicit `enable`. An
existing policy, including one that is disabled or needs fresh approval,
takes precedence over the built-in policy. SkillCraft stores the built-in
enrollment in its user state without writing a project policy file.

On the local OpenCode service, the first project turn can activate Home
when the Home Location independently lists the official Git package as
active and provides its own default model. Project-only registration never
authorizes Home enrollment. Other installation sources can activate Home
from an ordinary turn in the Home Location.

New scopes collect session and evaluation evidence and select all eligible
local skills. Reflect, scheduled creation and improvement, and automatic
publication of eligible candidates are enabled. `ab_before_apply` is `false`
for the built-in policy. Reflect and reviewers can spend native model quota.
Enabling A/B adds comparison requests. Check `status` to see which runner
has supplied a native model before expecting a background revision.

In Codex, managed Learning uses the signed-in native profile's file-backed
credentials for background model requests. It keeps the profile path in user
state and uses `auth.json` in an isolated runner profile. Explicit
`SKILLCRAFT_CODEX_HOME` or invocation-scoped `CODEX_API_KEY` still takes
precedence. Use a file-backed profile or an explicit credential source for
background requests when the native sign-in uses a keyring.

A durable owner instruction can create a skill with up to eight scripts.
The instruction can contain up to 360 characters.
SkillCraft prefers built-in Python templates when they fit the lesson.
`normalize-text` applies ordered trim, case, or whitespace operations.
`json-select` and `csv-select` keep specified fields in order. The model
supplies the template name, destination, and parameters. SkillCraft validates
the parameters, renders the bytes, and compares them with the staged files.
Run the Python templates under `python3 -I` with input on stdin and output on stdout.

When a built-in template cannot implement the lesson, Reflect may propose a
custom Python or shell script. A new skill with scripts requires a complete
durable owner instruction. The active project or home Learning policy
authorizes publication when `create`, `reflect`, and `auto_apply` are true
and `ab_before_apply` is false. These settings are built in after native
activation. `defaults.editable`, scope exclusions, and approved policy changes
also apply to new packages.

SkillCraft records the exact package and script hashes, checks paths and
syntax, reviews the package in an independent model request, and verifies
the published path and hash in the native catalog. Publication checks leave
the scripts unexecuted. Custom scripts can use the permissions available
when a later agent runs them. To retain text creation while blocking script
creation, set `defaults.editable` to `["SKILL.md"]` in an authored policy.

To exclude skills by exact ID across scopes, set `exclude` in the local owner
file `~/.config/skillcraft/learning-defaults.json`. Add `enabled: false` to
disable Learning across scopes. The preference `ab_before_apply: true`
requires A/B for the built-in policy. Approved independent cases can be
configured in an explicit policy as described below.

When a completion identifies an excluded skill, Learning discards the pending
prompt and feedback for that turn, even in a capture-only project. Replaying
the completion leaves previously completed responses intact. This cleanup
does not enable automation.

```json
{
  "exclude": ["private-skill"],
  "ab_before_apply": false
}
```

Use the optional `linked_skill_roots` list in the owner file to allow reading
linked skill sources in built-in scopes. The project keeps linked sources
read-only. Reflect can save a private, source-hash-bound patch for a confirmed
additive owner instruction. An exact alias to an independently enrolled home
or project skill can send a confirmed portable rule to the source's owning
scope. The owning policy controls publication, and the project that loaded
the alias writes only to its own Learning journal.

## Explicit enrollment

Enable learning for a project or for eligible local skill sources under home.
Install the SkillCraft plugin in Codex or OpenCode to collect conversation
events. Standalone SkillCraft can collect evaluation and review evidence.
Review and trust SkillCraft's bundled `UserPromptSubmit` and `Stop` hooks in
Codex before using conversation collection. Trust `PostModelRequest` for
model-step counting where the installed Codex exposes it. Scheduled Learning also
uses `PostToolUse` for tool outcomes. Review and trust that hook when enabling
scheduled collection. The optional `SessionStart` hook checks for gaps
when Desktop resumes a session. The marketplace package uses the Codex compatibility
manifest for hook discovery.
[Codex hook trust](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)
Completed quality evaluations and validated HTML feedback feed the same journal.
For a run with the skill loaded, set an explicit success, failure, or correction
verdict to use feedback as evidence. For a correction, include the changed
behavior in the comment. A completed review saves nonempty remarks on
`without_skill` runs as baseline feedback tied to the original run and case.
Baseline remarks carry no skill verdict and do not schedule revision work.
For live feedback, open the full URL printed by the review server. Its
fragment carries the session capability for reading and submitting feedback.

## Project configuration

Create `.skillcraft/learning.json` at the project root. For example:

```json
{
  "schema_version": 1,
  "enabled": true,
  "sources": ["sessions", "evals"],
  "skills": {
    "meeting-actions": {
      "source": ".agents/skills/meeting-actions",
      "auto_apply": true,
      "train": "evals/meeting-actions/train.json",
      "holdout": "evals/meeting-actions/test.json",
      "harnesses": {
        "codex": {"model": "gpt-6.2-sol#low", "optimizer_model": "gpt-6.2-sol#low"}
      },
      "editable": ["SKILL.md", "references/*", "assets/*", "scripts/*", "agents/*"],
      "tests": [["python", "-m", "unittest", "discover", "-s", "/verification/tests"]],
      "repeats": 3
    }
  }
}
```

Use project-relative source and dataset paths. Give training and holdout
cases distinct IDs, prompts, and paraphrase groups. Datasets use the same
format as quality evaluations. Keep holdout files outside deployable skill
resources. Set `harnesses` to each runtime required for
activation. Configure its model and authenticated connection as in the
runner guides. The first configured runtime supplies the optimizer by default.
To use Hermes for revision with any supported evaluator, add
`"optimizer": {"harness": "hermes", "model": "provider:model"}` to the skill's
settings, using the configured Hermes provider and model. Set an absolute
`home` in that object to select a Hermes profile.

For a Hermes-only loop, set `harnesses.hermes` with a `model` and optionally an
absolute `home`. Hermes uses the isolated file-quality runner on macOS and
requires deterministic checks for every scored expectation. Add an independent
`judge_model` in a supported Codex or OpenCode evaluation setup when the rubric
requires model grading.

Schema version 1 also supports automatic selection. For example, a
capture-only project configuration is:

```json
{
  "schema_version": 1,
  "enabled": true,
  "sources": ["sessions", "evals"],
  "selection": "all",
  "exclude": ["private-skill"]
}
```

By default, each call discovers all eligible local skills, including those
added after enrollment. This works in an empty project. Use `exclude` to
skip exact IDs. Use `selection: explicit` for a closed list. An existing
`skills` map with any `source` entry keeps that closed behavior when
`selection` is absent. Set `selection: all` explicitly to combine source
pins with discovery.

Check `approved_skills` in `learning.py status PATH` for local targets.
The broader `skills` list can include separately authorized links. A root
grant by itself allows observation and excludes the linked source from
scheduled improvement. Automatic Reflect and periodic Improve use the
enrolled policy. They can review eligible local skills without per-skill
datasets. Publication still needs sufficient evidence and independent
checks. Omit `automation` to keep an authored policy free of scheduled work.

Project discovery uses `.agents/skills`, `.codex/skills`, `.hermes/skills`,
`.opencode/skills`, and `opencode/skills`. Hermes also supports one level of
categories. Automatic discovery skips nested Git checkouts, known plugin and
marketplace locations or manifests, and installs identified
by Hermes bundle and Hub metadata. A standalone copy with no installation
metadata can be excluded by ID. If the same skill ID exists in several
eligible directories, pin its `source` by adding it to the `skills` map.

For example, if both `.agents/skills/report` and `.hermes/skills/report`
exist, losing read access to one copy does not make the other a unique
target. A failed manifest read affects that ID. A directory that cannot be
listed can hide other IDs too, so only verified pins remain eligible in that
scope. Restore access and check `learning.py status PATH` again. If both
copies are still present, the conflict remains until you choose a source or
remove one copy. Missing optional directories and recognized managed installs
do not create a conflict.

Symlinked skills require an explicit `linked_skill_roots` list of absolute
source directories. For example, add
`"linked_skill_roots": ["/path/to/checkout/skills/team"]` to a configuration
with `"selection": "all"` and run `enable` again. A skill directory link is
eligible if its final target is inside an approved directory and passes the
managed-source exclusions. SkillCraft checks the target again when binding
evidence or reading a revision source. Multiple links to the same source
count as one skill. Discovery alone gives Learning read-only access to
the linked source. An explicit [linked publication](linked-publication.md)
grant can authorize a reviewed patch for the source owner. Automatic text
updates and their rollback require the exact source and the separate
`linked_auto_apply` grant.

For capture only, omit automation and model-based evaluation settings.
To enable dataset-based revision in bulk, set `defaults` with shared
`harnesses` and dataset paths such as
`"train": "evals/{skill}/train.json"` and
`"holdout": "evals/{skill}/holdout.json"`. The optional `skills` map overrides
settings by ID. Run `enable` after preparing a new skill's evaluation data to
approve its inputs before model-based revision. Automatic promotion requires
`auto_apply: true`.

Scheduled evaluations of new drafts inherit `defaults.repeats` and
`defaults.timeout` in `selection: all`. Reflection uses the same configured
timeout. An enrolled skill can override those values in its own settings.
Each comparison uses the same deadline for all arms.

For background runs, set Codex's optional `codex_home` and `binary` paths
or OpenCode's optional `server` URL in the corresponding runtime settings.
If `codex.binary` is configured, enable records its executable identity and
content. The worker snapshots those approved bytes into a private temporary
directory and launches that copy. Run `enable` again after updating the
configured executable or app bundle. SkillCraft supports native executables
and Codex packages with a `codex-package.json` manifest using layout version 1.
The snapshot keeps the packaged executable, helpers, and resources together.
For an unrecognized launcher, configure the path to the native executable.
Leave `binary` unset to use the owner process's `SKILLCRAFT_CODEX` or normal
`PATH` discovery. Keep credentials in the authorized runtime profile or
process environment.

Approve the exact local configuration to start collecting. Enabling also
records the train/holdout dataset bytes and each in-project fixture identity
and hash for model evaluation. Dataset or fixture changes pause model work
until the owner enables learning again. A configuration change pauses learning
until the owner enables it again. The journal stores
message identities, version bindings, and short excerpts with recognized
credentials removed outside the skill directory. This includes common API
tokens and URI userinfo; it is not general PII filtering. Identified skill turns
can retain a short redacted answer excerpt so a later confirmation preserves
the concrete successful behavior.

```sh
"${SKILLCRAFT_VENV:-${XDG_DATA_HOME:-$HOME/.local/share}/skillcraft/venv}/bin/python" \
  "$SKILLCRAFT/scripts/learning.py" enable "$PWD"
```

Set `sources` to `["evals"]` for an evaluation-only comparison. To suspend
collection, set `enabled` to false. Existing journal and revision files stay
available for inspection.

## Home configuration

For home-wide collection, create `~/.skillcraft/learning.json` with
`"scope": "home"` and an automatic selection configuration, then approve it:

```sh
"${SKILLCRAFT_VENV:-${XDG_DATA_HOME:-$HOME/.local/share}/skillcraft/venv}/bin/python" \
  "$SKILLCRAFT/scripts/learning.py" enable "$HOME"
```

Home collection applies under `HOME`. An intervening mount point, project
configuration, or project marker (`.git`, `.hg`, `.svn`, or `AGENTS.md`) stops
home fallback. A session
at exactly `HOME` opts in even when `HOME` has a repository marker. The closest
project configuration takes precedence; a disabled closest project
configuration blocks home fallback. Home collection keeps its own journal.

### Cross-scope corrections

An ordinary turn or an automatic Hermes import can deliver a portable correction
for an exact skill version read in a project. The project and the owner (Home
or a project owning a linked skill) must each approve session capture, Reflect,
improvement and background work. Hermes also needs the same project's enrolled
profile with automatic import enabled. A manual import does not dispatch lessons.
The original conversation and artifacts stay local. The owner receives the
rule and its attribution, controls the editable paths and decides whether
comparison and publication are allowed.

Review `home_lessons` in project `status` or `preview`. A `pending` rule awaits
delivery. The profile keeps its local record while the shared project tracks
delivery. The source receipt, the owner's record of the rule, the observation
and the queue entry change in one SQLite transaction. Completed turns and
workers recheck the project, owner and any originating Hermes profile when
opening the owner journal, after waiting for a writer and before committing
the transfer. If a reader blocks the commit, each retry checks again.
The checks cover the approved evaluation inputs and the identity of
automatically enrolled projects. Changes observed after a successful
commit can prevent a wake but cannot undo the receipt.
If an approved transfer loses a grant during these steps, both journals
roll back and the rule stays `pending` until the original grants return.
Retries while a grant is missing leave the rule pending. An existing
`needs_review` decision stays in place. Workers and completed turns can
skip a paused route to deliver later approved corrections. A paused owner
or profile does not stop independent work in an approved project.
The shared project scheduler also checks for pending Home corrections.
It can wake the project worker when the original directory and approvals
return. Home receives the correction in its own queue and applies its own
schedule. If automatic draining is off, the correction can wait for an
eligible Home turn. Profile-only records and corrections awaiting manual
review stay local.

A `forwarded` rule reached the owner. If approval changes immediately
after delivery, the status stays `forwarded` and the reason records the skipped
worker wake. A `duplicate` matched an existing lesson. Neither status implies
a model call or publication. A `needs_review`
reason identifies a nonportable correction, missing approval, disabled background
work or changed source. Authorized local capture continues when background work
is off. Enabling background work later does not automatically approve a held rule.

The worker rechecks the original outbox, approvals and version before using
queued evidence, including model retries. Revocation stops further calls.
A denied launch releases its unused reservation. A previous attempt that
actually ran still counts. The owner rechecks approval before publication.

Ordinary task Reflect can also identify an enrolled personal skill as the
owner of a transferable suggestion. The project keeps the task conversation
and files local. The project cannot edit the personal skill. The Home worker checks
both enrollments, the exact source version and the originating decision.
The proposal must use ordinary words or vocabulary already in the owner's
instructions. A local project reviewer must confirm the exact rule against
verified results. For dialogue evidence, a separate examiner first checks
the actual work without seeing the proposed rule. An unsupported or private
proposal stays in the project. Only a bounded rule, its condition and
provenance go to the enrolled owner. Home reassesses the rule, the exact
diff and both policies. Before intake and publication the local validator
rebuilds the originating evidence in the project without forwarding that
material to the Home model or journal. Inferred rules cannot count as direct
user instructions.
A linked source without its own verified enrollment remains read-only.

If Home is busy, the project worker releases its own lock and waits for
Home before handing off the pending rule. A manual `work` invocation can
therefore wait for another review to finish. Capture hooks return without
waiting for that handoff. A targeted retry passes only the selected rule.

Home checks the current project evidence and destination version before
committing a group of inferred lessons. A concurrent project journal write
can postpone the group until another eligible project wake. With a timer,
only a confirmed handoff is eligible for automatic Home processing. Without
a timer, an unfinished lesson stays eligible for the next project wake.
If the project disappears before delivery, its journal keeps the lesson and
the evidence. After a verified return the running shared scheduler checks the
existing Home receipts. A stopped per-project timer needs another client event
or an explicit `scheduler-tick`. A missing receipt or an
unfinished timer handoff can wake the project worker without another chat
turn. Home rechecks the original evidence and target before accepting the
lesson. A timer-driven delivery leaves review to the enabled Home timer
under its own quiet period and budget. A manual receipt or review decision
stops automatic delivery.

Through 0.1.16, a pending timerless import and a manual import could both
have the same `received` receipt. Home keeps these ambiguous entries manual
on upgrade. To resume one, review the project and Home approvals, then run
the targeted Home import explicitly with the original project and witness.
The worker checks the route again and reuses the saved observation.

A combined or ambiguous skill read, a project-bound instruction, a stale skill
version, or a stale approval keeps a correction from publishing. A route is
rechecked before review and publication. A replay of the same lesson for the
same home path does not draft another candidate. The existing no-A/B owner-rule
and static revision checks govern publication. If the home policy requires
A/B, a cross-scope lesson remains available for review.

Home automatic selection includes `~/.codex/skills`, `~/.hermes/skills`, and
`~/.config/opencode/skills`. The native Hermes plugin uses only the active
profile's Hermes skill root, including one category level. Explicit selection
works at home as well. See the [configuration reference](configuration.md#root-fields)
for the full list and the rules for linked sources.

To send experience from a named profile's own skills to the shared home
journal, set `"hermes_skill_home": ".hermes/profiles/work"` alongside
`"scope": "home"` and `"selection": "all"`. Re-enable shared Learning and
enroll the named profile. This scopes shared discovery to the chosen Hermes
skill root and keeps each profile journal separate.

```sh
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" enable "$HOME"
hermes -p work skillcraft enable "$HOME" --auto-import
hermes -p work skillcraft status "$HOME"
```

## Local Hermes chats

Install and enable the SkillCraft Git plugin in the Hermes profile that hosts
the chat. The plugin registers the shared skill as `skillcraft:skillcraft`.
To journal the use of a project skill, enroll its local source with the project
configuration above and include `sessions` in `sources`. Use the same Hermes
profile for enrollment, the chat, and status.

```sh
hermes skillcraft enable "$PWD"
hermes skillcraft status "$PWD"
```

Hermes status reports shared-policy and selected-profile approvals separately,
including `status`, `reason`, approved `config_sha256`, the current
`policy_sha256`, and a `remedial_command`. If both hashes are stale after
reviewing a policy change, refresh both existing approvals in one explicit operation:

```sh
hermes -p work skillcraft enable "$PWD" --refresh-profile
```

This command requires both prior approval records to exist. It preserves the
profile's automatic-import choice and the shared policy's model settings.
If only the shared approval needs repair, `status` suggests enabling shared
Learning alone. This leaves the current profile and its import choice intact.
When the profile needs enrollment, review the suggested command. It includes
`--auto-import` only if a readable prior profile approval recorded that choice.
For a missing or invalid profile approval, explicitly choose whether to enable
automatic import.

Open a local chat in the project and ask Hermes to use `skill_view` to read the
enrolled skill. After checking the answer, reply `I verified it works.`,
`I verified this result is correct.`, or give a correction in the next message.
Hermes records evidence when the successful tool result identifies the enrolled
`SKILL.md` with its complete contents and the version matches through
the final reply. Use a fresh chat to verify a read if Hermes has already cached
the tool result. A reference-page read or an unchanged-result stub is
insufficient on its own.

The Hermes journal lives under `$HERMES_HOME/skillcraft/learning/` in that
profile. When updating the package in the same profile, keep the Git source
fragment `#plugins/skillcraft` and follow the
[installation and update steps](https://github.com/pnpwin/skillcraft#install-and-configure).
To forward evidence automatically, first enable regular SkillCraft
Learning for the same project, then run this command from the project root in
the Hermes profile that owns the chats:

```sh
hermes skillcraft enable "$PWD" --auto-import
```

For the home configuration, enroll the same scope in Hermes with:

```sh
hermes skillcraft enable "$HOME" --auto-import
```

SkillCraft forwards verified feedback and adds the completed turn's messages
and model steps to the shared counts. With both project enrollments current
and `ab_before_apply: false`, completed turns also wake scheduled task Reflect
when work is due in the active profile. Ordinary task requests and replies
stay in that profile's journal. The worker uses model settings approved in
both scopes, rechecks approval during model work and before publication, and
verifies the published skill in the profile's native catalog. Existing
connected profiles use their current approval.

An automatic wake stays bound to its original project, profile and state
directories and to the selected profile journal. The worker and idle timer
recheck them and both approvals before opening the lock, after acquiring it
and before passing it to the child. The private `--hermes-origin` argument
identifies the original project, profile and state directories for this
handoff. The private `--hermes-journal` argument carries the selected
journal's device and file numbers. The child checks the original directories
and inherited lock before reading any journal. A copied directory at the
same path or a link to another enrolled project cancels the handoff.
After finding work, the scheduler checks the selected directories and
journal again before reading foreground timing. The timing scan keeps
that selection even when another project needs the same scan. Before
saving the decision, the scheduler checks the selection under the
registry lock. If it changed, the previous registration stays intact.
Task work and recovery open an existing database and check the file
again before using it. If the file
disappears or changes identity, restore the original journal before retrying.
The initial capture in a newly enrolled profile can still create a journal.
If only the selected journal is missing or replaced, an approved standard
timer waits for that file to return and checks on its usual idle interval.
If approval ends while the file is absent, only possible local publication
recovery can keep the timer waiting. It rechecks approval before acting.
If the handoff itself was cancelled, the next eligible wake can retry.
To intentionally use a different existing journal in the same profile,
run `hermes skillcraft enable PATH --auto-import` again, then complete a new
turn in that profile. When a standard timer still holds the lock, the
private registry records a digest of the selection for this handoff.
New activity binds the request to both current approvals. Managed profiles
use their existing defaults record. Creating the first explicit Hermes policy
with `enable PATH --harness hermes --model MODEL` can also select the current
journal for transfer after a new turn. At its next check the old
timer can pass its lock to a new timer bound to the approved journal.
The private `idle-timer --renewal` argument identifies this handoff. The
new timer clears only the matching request and checks the remaining idle,
retry and budget delays. Replacing the file alone cannot redirect a timer.
The worker checks the same selection again before saving an idle delay
or a result and before looking for more work. A stale handoff at startup
leaves the original queue pending without adding a retry delay.
Restore the original location and approvals for the next eligible wake.
With the timer off, another completion can provide that wake.

The private `work --hermes-wake` argument carries the parent's decision.
An `approved` wake can resume a running batch after checking the current
approvals. A `revoked` wake can only recover interrupted tasks locally in
the original profile. The worker checks both approvals under the inherited
lock and before each recovery, including after waits for publication or
journal access. A temporary read error on either approval or incomplete
settings pause recovery even if the other approval is missing. The worker
holds the enrollment lock through each item's commit. Before a configuration
directory exists, recovery and initial enrollment coordinate through the
project directory. A rollback that already restored files keeps its receipt.
If approval returns, a fresh wake can resume the remaining tasks. Repeating
the old command cannot start ordinary work. A worker discards older commands
that omit the argument.

After an interrupted automatic sync, reopening or continuing the same session
lets the adapter check its last completed pair against the shared journal.
Only the selected profile and session are eligible for this retry. Mirrored
attempts keep their original identity. The shared copy adds no publication
rights and no second credit for the same result.

Enrollment without `--auto-import` keeps collection in the profile journal.
To import that journal explicitly, set
`HERMES_PROFILE_HOME` to the source profile directory (`$HOME/.hermes` for the
default profile on a standard installation).

```sh
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" \
  import-hermes "$PWD" --from-profile "$HERMES_PROFILE_HOME"
```

Both enrollments must match the current project configuration. The command
reports imported, duplicate, and skipped entries. Import accepts feedback from
completed turns when both scopes select the same skill source and the recorded
version matches the current skill. New evidence queues a check under the existing evaluation
and promotion requirements.

Two enrolled profiles can use the same native message IDs. The shared
journal compares the retained correction, skill version and case before
counting a duplicate. For a version-bound reply at the 700-character
preview limit, import waits for the matching session receipt. Repeat sync
or import after the receipt becomes available. The approved text is checked
against protected examples before it can teach a lesson.

To recover feedback from one older local chat, select its session ID in the
same Hermes profile and run:

```sh
hermes skillcraft recover "$PWD" --session SESSION_ID
```

Recovery checks the original final reply against a previously recorded
SkillCraft binding for the current skill version. The feedback must directly
follow that reply in the native transcript and belong to a completed turn.
The command reports skipped and duplicate records, including chats without a
verifiable version binding.

## Historical dialogues

> [!WARNING]
> Archived dialogue can contain passwords, API keys, and other sensitive data.
> SkillCraft masks recognized secrets. Undetected values can remain in the local
> journal and reach the configured LLM provider during Reflect. This applies to
> `--run`, `--reflect-repeated`, and imported work processed later, even with
> `ab_before_apply: false`.
> Use `--preview` for a local count without saving observations or calling the model.

Run `learning.py import-history` from Codex (including local Codex in ChatGPT
Desktop), OpenCode V2, Hermes or a non-interactive shell. Any caller can choose
any of the three sources, including its own. The enrolled Learning policy
selects the Reflect runtime independently. For example, Hermes can import an
OpenCode dialogue and have Codex review it. No previous SkillCraft observation
is required. Live collection, `import-hermes` and `recover-hermes` keep their
separate roles for already captured feedback.

Use the exact enrolled project or home with `sessions` and Reflect approved.
The recorded working directory must resolve to that same scope. Pick original,
local, owner-authored sessions. Select one source and one existing, absolute,
owner-controlled profile per invocation. Resolve symlinks first and keep
profiles outside project directories.

| Source | Select with `--profile` | `--session` and `--turn` |
| --- | --- | --- |
| `codex` | Enrolled `codex_home`, otherwise `$HOME/.codex`. With a different runtime and no Codex settings, specify both `--source codex` and the standard profile. | Local thread ID and completed turn ID from `thread/read`. |
| `opencode` | The native data directory `${XDG_DATA_HOME:-$HOME/.local/share}/opencode` containing `opencode.db`. | Original V2 session ID and user message ID. The turn needs a completed final answer and a successful idle event. |
| `hermes` | The Hermes home containing `state.db`. Also enroll the same scope with `learning.py --hermes-home "$HERMES_HOME" enable "$PROJECT"`. | Local session ID and the user message UID. Select a top-level CLI, TUI, Desktop or one-shot session with a stable recorded directory. |

Omitting `--source` keeps the original enrolled Codex workflow. For a CLI
outside standard locations, enroll the absolute Codex `binary` path. OpenCode
and Hermes use read-only native SQLite snapshots. Unsupported formats or
unproven scope stop the import. Known automation markers are filtered. A
programmatic OpenCode prompt without markers can look identical to owner input.
Only select sessions whose origin you know.

Repeat `--session` or `--turn` for several IDs. A selected turn must identify
one completed exchange within the chosen sessions. Ambiguous, missing or
unfinished selections stop the command before saving. Without `--turn`,
incomplete exchanges are skipped. For a contextual correction, select the
completed correction turn explicitly.

```sh
PY="$SKILLCRAFT_VENV/bin/python"
LEARNING="$SKILLCRAFT/scripts/learning.py"
"$PY" "$LEARNING" import-history "$PROJECT" --source opencode \
  --profile "${XDG_DATA_HOME:-$HOME/.local/share}/opencode" \
  --session "$SESSION_ID" --turn "$TURN_ID" --preview --json
"$PY" "$LEARNING" import-history "$PROJECT" --source hermes \
  --profile "$HERMES_HOME" --session "$SESSION_ID" --turn "$TURN_ID" --run --json
"$PY" "$LEARNING" import-history "$PROJECT" --session "$THREAD_ID" \
  --turn "$FIRST_TURN" --turn "$SECOND_TURN" --reflect-repeated
```

Preview counts eligible local inputs without storing dialogue or invoking
Reflect. Saving prints a privacy warning to stderr. The journal stores bounded,
redacted excerpts and source identities. SkillCraft checks complete source
text against protected holdouts before retaining excerpts. For JSON strings
it checks the original and decoded spellings. Recognized private values are
masked before clipping. Other text keeps its original spelling. Reflect
also masks previously imported excerpts when reading them, leaving existing
journal rows unchanged. An archived instruction that now needs masking can
supply context only. If holdouts are active, Reflect skips older imports
whose full source was checked before JSON decoding was supported. Import
the same source again to refresh the check in place. For a changed preview,
this requires the same profile and full source digest, and the saved context
must match after masking. A different teaching classification or incomplete
match keeps the old record out of use. When skills are excluded,
each source turn needs recorded bindings that rule them out.
During automated collection, a bound Codex or OpenCode reply keeps a local
digest of its source directory until the message is deleted. Hermes uses the
original profile's reply receipt. A missing profile proof, including an older
unscoped binding, cannot clear an exclusion or authorize a paired revision.
Historical imports do not advance live activity or supply measured outcomes.

Without turn selection, it imports only explicit durable owner teaching using
the teaching turn alone. State the future-session scope explicitly, for example
“Remember: For future sessions, always preserve the owner in action lists.”
The Russian form is “Запомни: Для будущих сессий, всегда сохраняй владельца в
списке задач.” Several directives can use one opening future-session scope.
For example, “Remember: For future sessions, write reports in Russian and
include timestamps in UTC.” With `ab_before_apply: false`, the text publication
check compares the candidate with the full owner instruction, including the
common scope and all directives. An existing skill still requires an additive
change bound to its enrolled version. A separate scope or condition introduced
by a later directive routes the teaching turn to private review. A selected
contextual turn can also produce a private draft.
A historical assistant reply supplies context and cannot prove that a tool or
script worked.

`--run` processes only the selected imported work through the existing Reflect
queue and model budget. A due scheduled batch keeps priority. Qualified explicit
teaching follows the current publication policy, including `ab_before_apply`
and the checks for scripts. Import with no mode flag saves eligible observations
for ordinary Learning. All three native readers feed the same queue.

Use `--reflect-repeated` to compare 2–12 explicitly selected completed turns in
one review. It pairs each owner request with the final answer from that same
turn and compares the pairs for repeated, actionable requirements. It checks
holdouts and excluded skill bindings before sending redacted excerpts of up to
4,000 characters per request or answer to the approved optimizer.

Each saved lesson cites at least two selected turns with exact quotes from
their requests and answers. The answer provides reported outcome evidence.
The command saves each lesson in the local journal and gives it one entry in the
ordinary Learning queue. Learning checks the current skill instructions for
coverage and stages a draft when the cited evidence supports a useful change.
The report includes the queue decision or the reason work is pending. A due
scheduled batch keeps priority and the ordinary Reflect model budget applies.
The current policy governs A/B and automatic publication. A lesson inferred
from contextual requests may produce a private draft. Automatic publication
requires exact durable owner teaching and the existing publication checks. A
text-only publication preserves the owner's complete addition. Changes to a
script or reference require the owner to explicitly direct edits to the changed paths and pass the
applicable independent checks. Learning checks the complete original evidence
set against the current holdouts, exclusions, and native skill bindings before
publishing or retrying a write.

This mode can review turns already processed by ordinary Reflect. Repeating
the same eligible inputs under the same policy reuses the saved lesson and
resumes outstanding queue work without repeating a completed review.

Immediately before an automatic write, SkillCraft rereads the archived source
turn and later owner inputs from the approved local source profile. The latest
owner input must be the same durable instruction, either the original or an
exact restatement. A later different or unreadable owner input leaves the
candidate private for review. The same check applies when retrying an unwritten
candidate. Later inputs stay local to the check. An inconsistent Hermes
owner-message order prevents automatic publication. A late OpenCode exclusion
blocks the next model launch or retry and the final write, including when
the excluded turn supplied context for a correction.

### Unattended history import

After enrollment, use absolute paths and the same owner environment. Keep
the selected native profile available to subsequent workers. Set `HOME`,
`XDG_DATA_HOME` or `HERMES_HOME` as appropriate. For `--run`, make the approved
runner available non-interactively. Keep credentials out of crontab and
restrict access to logs containing native IDs. Substitute the actual local
paths and IDs in this example. Scheduling belongs to the caller.

```cron
HOME=/srv/learning
PATH=/usr/local/bin:/usr/bin:/bin
XDG_DATA_HOME=/srv/learning/.local/share
15 2 * * * /opt/skillcraft/venv/bin/python /opt/skillcraft/scripts/learning.py import-history /srv/learning/project --source opencode --profile /srv/learning/.local/share/opencode --session SESSION_ID --turn TURN_ID --json --run
```

Use `--json` for one [versioned JSON object](history-import.schema.json) on
stdout. Check `contract` (`skillcraft.import-history.v1`), the exit code,
`status` and `reason`. The output omits free text, excerpts and profile paths.
Without this flag, the original CLI report can contain lesson text.

| Exit | Meaning | Caller action |
| --- | --- | --- |
| 0 | Preview, accepted, unchanged, ineligible or completed review | Inspect counts and queue outcomes. No eligible turns and no candidate are valid outcomes. |
| 1 | Import or local runtime failure | Check the local store and runner before retrying. |
| 2 | Invalid arguments, selection, scope, profile or approval | Correct the input or enrollment. |
| 3 | Source changed or Reflect blocked or failed | Inspect the stored work and current owner policy. |
| 4 | Reflect deferred, including a due scheduled batch or budget limit | Retry the same selection when eligible. |

`deliveries` pairs the native session and selected turn with its context
`anchor`. `imported` counts newly saved ordinary observations. `skipped` counts
protected, excluded or unproven, and non-reusable inputs. Repeated review
reports `lessons` separately. Use `queue_id` to join a delivery or run result
to its `queue` receipt. A completed queue entry only means the worker handled
it. Inspect `outcome` and `candidate_id` for the actual decision. Missing
matching evidence leaves the outcome `unknown`.
Keep each result with the selected Learning scope. Queue IDs are local
to a journal and the same candidate ID can occur in different projects.

Overlapping saves serialize per project. Replaying a completed delivery
preserves the original evidence and skips a second Reflect call. A retry can
resume its own pending work. Equal lessons can share a queue entry across
observations (`shared_lesson`). Live feedback (`already_captured`) and older
receipts without a source proof (`legacy`) stay separate from a new delivery.
An existing source whose content changed cannot silently replace the stored
observation. Recheck the selection if the command reports `source_changed`.

## Collection and promotion

After enrollment in event-driven Reflect, the shared journal tracks three
independent thresholds. A local checkpoint is recorded for every 10 user messages
or final replies, every 10 completed user/assistant pairs, or every 10 unique
completed tool calls. Thresholds crossed during one completed turn share a single
checkpoint. Each tool call needs a native identity and completion evidence.
Errors can count as completed calls. Only verified outcomes and owner feedback
qualify as lessons. Intermediate tool traffic, subagents, and SkillCraft's own
evaluation runs stay out of these counts. Checkpoints alone use zero model calls.
Older enrollments and the per-skill checkpoint workflow retain their cumulative
15-message and 15-model-step thresholds. Model-step history remains available
for diagnostics. Scheduled model calls require due automation, current owner
approval, valid model and input settings, and eligible training evidence. For
`selection: all`, ordinary per-skill revisions also require current approved
train/holdout datasets and fixtures. Scheduled creation can use approved
deterministic cases and may save a draft before an independent holdout exists.
When a holdout exists, SkillCraft checks the source turns and the actual author
input, including structured checks, before drafting. If they overlap, the item
returns `awaiting_checks` without calling the author. This check also applies
to later batch slots and to drafts with automatic comparison disabled.
Without scheduled `automation`, the ordinary revision worker may call models
only for a skill with its own approved model settings and eligible evidence.
A scan with no eligible batch items makes no drafting calls. A scheduled
worker can still assess completed tasks with the separately approved
[benefit judge](configuration.md#optional-benefit-judge) or run
[follow-up comparisons](configuration.md#follow-up-comparisons).
Each requires eligible evidence and available budget.
A signal with an unknown skill or version can support a new skill when a
project-approved case confirms the result. Revising an enrolled
skill requires its verified version. Repeats of the same case and input count
once.

Codex uses `UserPromptSubmit` and `Stop` for turns and `PostModelRequest` for
completed model requests. The pending turn can hold a fingerprint of the
[Python check](configuration.md#python-runtime) for local request and tool
events. It contains neither the prompt nor the interpreter path. A new
accepted prompt replaces it and a successful Stop clears it.
A supported local rollout can bind
a successful command in that turn when it identifies the enrolled `SKILL.md`
and returns its exact bytes. This also covers command wrappers that preserve
the path and complete output. The package fingerprint must match the source
observed at both hooks. Missing rollouts, unsupported records, partial reads,
and changed files leave the turn unbound. OpenCode follows execution and inbox
events, then verifies the skill body in persisted attachments or successful native skill tool
results against the enrolled version observed at the start of the turn.
During primary model resolution, OpenCode can verify earlier completed
outputs and save the approved artifact baseline for the new tracked turn
before the model's tools can write outputs.

One reproducible defect can queue a revision. A/B imports use completed
deterministic and independent judge grades. Automatic publication also needs
independent holdout coverage and a fresh, controlled A/B result.
Ordinary English or Russian confirmations, failure reports and corrections
are recognized when they can be attributed to the preceding skill use. Add
`[skillcraft-case:case-id]` to link feedback to an existing case. A
correction to a deterministically graded failure can trigger an immediate
review at the next checkpoint. Confirmed successes linked to existing cases
must also pass when the candidate is tested. Test prompts and holdout evidence
stay with the evaluator.

Each proposal starts in an isolated copy. The worker preserves frontmatter,
limits edits to approved resources, and compares the candidate with the
original and clean baseline using the same frozen checks. A candidate needs
a reproducible gain and no per-check regression across the configured runtimes.
A review outcome or technical failure alone cannot activate a new version.

Before automatically replacing an existing skill, Learning independently
reviews the changed instructions for preserved conditions, exceptions and
scope. It checks that comments survive verbatim and that moved instructions
load before use. A missing or incomplete review blocks publication; the
review is checked again against the source, candidate and current policy
before writing, including on retry. Review a candidate with intentional
deletions or comment rewrites and apply it explicitly. The direct Reflect
path for an exact, owner-authored text addition keeps its existing checks.

Scheduled revisions, Periodic Review in `improve` mode, and Reflect can
add or update files under `scripts/` within an enrolled skill's approved
`editable` patterns. With `improve: true` and `auto_apply: true`, they
use the same automatic publication path under the current Learning approval.
For drafts inferred from ordinary tasks, automatic script and reference
revisions also require two independent checked results. Missing checks
keep the entire draft private, including a change to SKILL.md.
An explicit per-skill `auto_apply: false`
keeps its candidates in review.

Learning stages the complete revision privately and checks paths, permissions,
UTF-8 text, Python or Bash syntax where applicable, and skill structure. The
independent LLM reviews the exact diff with execution tools disabled. The
candidate script stays unexecuted during review and publication. A successful
publication records `applied_checked` and `code_verification: static_review`.
The publisher rechecks the approved policy and hashes and verifies the native
catalog path. If validation or review fails, the draft remains available for
review. With `ab_before_apply: true`, the publisher also requires text-only
A/B. Independent model calls reason about each skill snapshot and the same
approved scenario without execution tools. Deterministic checks score their
answers and text artifacts. Publication requires a reproduced holdout gain,
preserved protected cases, and complete comparisons across the configured
harnesses. This measures predicted behavior from source. Use approved text
fixtures and reproducible expectations. Cases requiring setup commands or
unsupported inputs stay in review. Changes to the skill description can be
reviewed separately with native selection checks.

After publication, a harness can invoke the script with its normal execution
permissions. Runtime behavior remains unverified by the static publication
path. Enroll script paths in automatic publication only when that level of
verification is sufficient for the skill's intended use.

Find the candidate ID in the report or in `candidates` and use it with
explicit `apply` to run the isolated tests.
For other enrolled source directories, `apply` and `rollback --candidate`
require the exact source to remain selected in the current Learning enrollment.

Explicit apply of executable changes runs the owner's approved `tests` offline
in isolated copies. Each command starts in the candidate directory. Use
`{candidate}` and `{verification}` in arguments for portable paths to the
candidate and frozen original. Missing tests or isolation block apply.

On macOS, SkillCraft uses the local `/usr/bin/sandbox-exec` profile and
the interpreter running SkillCraft for Python commands. Tests can import the
standard library and bundled code. User and third-party site packages are
outside the profile. Use a command
such as `["python", "-B", "-m", "unittest", "discover", "-s", "tests"]`.
Keep test outputs in the temporary directory. If macOS cannot run the
sandbox or the approved command, resolve the reported problem before retrying.
SkillCraft does not look for a container runtime or image on macOS.

Approve only trusted tests. The sandbox blocks network access and limits
writes to scratch. Native process and file limits are supplemented by
sampling the test process group and scratch usage. Sampling can miss short
spikes. Each command runs as a single process. The profile denies child
creation, including subprocesses launched by a test runner. Run tests in
process or provide separate command vectors in `tests`. Each command gets
fresh scratch space. A failed command stops verification.

On other platforms, pre-load a trusted validation image in Docker or Podman
and set `SKILLCRAFT_TEST_IMAGE` in the worker environment. The container paths
are `/candidate` and `/verification`.
The `apply` command runs the isolated tests on the staged package before writing. A new skill can
use existing `defaults.tests` or a same-name `skills` override with
`selection: "all"`.

## Inspect and recover

Use `status "$PWD"` to see counts, evidence grouped by independent case and
skill version, a deterministic next action, and the latest revision outcomes.
The `preview "$PWD"` command gives the same eligibility explanation without
starting the worker. Both commands inspect the journal and can initialize its
schema. The evidence and history summaries contain metadata rather than feedback
text, transcripts or proposal contents. The existing `revisions` field also
provides local revision paths. Revision directories contain the proposed diff,
A/B reports, usage when available, and the promotion or rejection reason.
The source content and permissions must still match the tested version at
activation. The worker checks the displaced tree after exchange so a
concurrent edit can be restored. A supported same-filesystem atomic exchange
is required for auto-apply.

Use `rollback "$PWD" REVISION_ID` to restore a recorded backup. Rollback
checks the currently installed hash before switching directories.

After upgrading, if Hermes discovers copies named `.promotion-…` or
`.rollback-…` next to a skill, run `repair-exchanges "$PWD"` in the enrolled
project. It archives copies that match the hashes and permissions in completed
revision records and lists other matches under `unverified`. It preserves the
active skill, journal history, and rollback records.

To import an existing run by hand use `ingest WORKSPACE --project "$PWD"`, with
`--feedback FILE` for an already generated review file. If the review was
generated with a grading selection, also pass the same `--selection FILE`.
Repeat imports are idempotent. Feedback imports report `new_evidence` and
`new_baseline_feedback`. The `status` command shows the number of baseline
remarks in the journal. A worker picks up pending checkpoints the next time
a hook or `work "$PWD"` starts it. Failed and interrupted optimizer attempts
keep their evidence. A later checkpoint can retry when new evidence or changed
optimizer settings produce a different request.

For the ordinary per-skill revision worker, if a saved proposal's code or A/B
verification is blocked, fix the owner-controlled tests, evaluator settings, or
validation runtime and run `work "$PWD"` to queue a validation retry using that
verified proposal. `work "$PWD" --retry-blocked` requests one durable
validation-only checkpoint for this workflow; it does not call the optimizer
and requires a hash-verified proposal for the same source and optimizer request.
With scheduled `automation`, use plain `work "$PWD"` to check the persisted due
time or resume an interrupted batch; the scheduled worker clears
`--retry-blocked` checkpoints. Failed or interrupted optimizer calls still wait
for new evidence or a changed optimizer request.


### Continuous review after a task

New Reflect enrollments use continuous review by default. To pause it for all
scopes while keeping ordinary Reflect, set `"continuous_learning": false` in
`~/.config/skillcraft/learning-defaults.json`. Remove that key to restore the
approved enrollment settings.

The native adapters record completed turns locally. The fast path stores a
turn identifier or an exact correction in SQLite. An eligible turn can wake
the worker before the next deadline. A scheduled pass takes priority and
clears matching early work. Repeated delivery of a completion is idempotent.
A short follow-up can be reviewed with the preceding exchange. The reviewer
decides whether it corrects a reusable procedure. An acknowledgement alone
has no teaching authority.

Capture distinguishes a catalog entry, a version-bound load, tool actions,
a demonstrated result and feedback. A successful tool call alone cannot
support publication. Where adapters expose structured outputs, the evidence
can include test summaries, CI results, matching fields after an edit and
readback, measured aggregates or slide rendering facts. Observations remain
distinct from independently validated outputs. Missing native data stays
unknown. Hermes also reports skill lifecycle and review signals. Shared and
profile-local journals retain their separate approval checks.

When grouping work across chats, the worker can compare summaries before
the tasks have journal IDs. Before each send, including after a wait, it
matches the selected turns to their current sources and rebuilds the
summaries. A changed Goal, Home exclusion, protected example or changed
summary can stop this comparison. The worker keeps earlier attempts and
rechecks the remaining tasks before recording any local groups. It can
still review unrelated eligible work. Losing approval for the entire
project stops local grouping too. It uses cited matches to choose
comparisons. The edit still requires the original validated evidence. The
worker checks the used skill and current catalog before proposing a new
procedure. It keeps an unsupported suggestion private.

Recoverable target ambiguity, incomplete context, inaccurate quotes or a
stale local version can receive one fresh pass against the original evidence.
The pass keeps the first decision and links the new lesson by `retry_of`.
An independent example can bring back earlier unconfirmed work. A conflicting
rule, missing write access or failed independent qualification cannot
authorize an automatic write. See [linked publication](linked-publication.md)
for proposals and separate grants. Inspect `automation.settings`, the queue,
`lessons`, `outcomes` and the resource report with `learning.py status PROJECT`.
The [configuration reference](configuration.md#continuous-learning) describes
the timer, retry limits and defaults. [Version outcomes](continuous-outcomes.md)
explains the denominator for first-pass success and reversible maintenance.

## Periodic review

Periodic review considers eligible manually created skills and SkillCraft publications
in the enrolled project or home scope, using signals, confirmation and exclusions.
Manual targets do not create publication records. An explicit automation with
Reflect and Improve inherits periodic Improve when this section is omitted.
The inherited policy uses adaptive intervals and a limit of 10 skills.
Set `enabled: false` to disable it. `include_existing` defaults to `true`.
Set it to `false` to exclude new manual targets. Managed owner preferences accept
`periodic_review.enabled` and `periodic_review.include_existing`. It groups pending publications by target.
Manual filesystem edits outside SkillCraft publication are not a publication
history. For a revision, the comparison includes the active version, the version
before the first pending publication, and a clean no-skill baseline. For a new
skill it compares the active version with the clean baseline. A missing predecessor
is recorded rather than silently treated as a successful comparison.

A policy containing only `enabled` or `include_existing` switches keeps the
inherited schedule when Reflect and Improve are enabled.
In a custom policy set `mode` to `audit` or `improve`. `interval_days` defaults to 7 and
`max_skills_per_batch` to 3. The separate deadline is stored in the Learning
SQLite journal. A completed turn or idle timer can wake the existing worker after the
deadline. The automatic preset reviews up to 10 skills in improve mode daily,
or every 7 days when pre-apply A/B is enabled. Explicit intervals take priority.
Use `work "$PWD" --periodic-review-now` to request a review immediately without
moving that deadline. Configure and approve the policy as described in the
[configuration reference](configuration.md#periodic-review).

The worker records the review ID before selecting skills. It visits new
targets first, then the least recently visited ones. When visit history and
review priorities tie, it audits dated publications oldest first, followed
by undated work. The target path breaks remaining ties.

During automatic planning it rechecks the grant between sources, before
journal reads and after waiting for SQLite. If approval changes or cannot
be read, the review stays open with its original deadline. Restoring
approval lets the next eligible wake resume that ID. It rebuilds an
unfinished selection or reuses the saved list and skips finished items.
A protected automatic rollback saves a receipt with the candidate before
the worker records it in the report and journal. If the worker stops between
these writes, it can finish the same review without another comparison,
publication or rollback. A committed result needs only the final report.
The preceding Learning result is kept.
A forced review reports a planning approval error directly.

After selection, quality and description comparisons recheck approval before
opening the next dataset or fixture, copying a fixture, reading more evidence
or retrying a SQLite read. A file operation already in progress can finish.
If approval is withdrawn or an approved input becomes temporarily unavailable,
the automatic worker pauses the same review. Restore the original input and
approval to resume. Finished items stay complete. A forced review reports the
problem on the selected item. The final consent check still runs before a model
request.

The saved selection includes a digest of the scope's validation and automation
approvals. Selection checks holdouts across skills. Re-enabling with unchanged
approvals lets a paused review continue, including a wait for OpenCode. If
the approved inputs change, or a selection from an older release has no
digest, the worker closes the review as `stale_inputs` and keeps completed
items and their results. The next scheduled or forced review selects pending
work under a new ID. Editing a dataset does not approve it.
If a rollback already finished on disk, the worker can complete its journal
entry under the original review ID. When the report still says `audited`, it
checks the candidate receipt, publication, predecessor, directory identity,
permissions and owner pin. A manual restore or a legacy candidate without
that receipt cannot establish which review performed the rollback.
For an automatic revision interrupted
before catalog confirmation, a stale selection cannot finish publication.
The worker restores the exact predecessor only if the grant, original
directory identity and both snapshots still match and the owner has not
pinned or adopted the revision. Check an item marked `needs_review` manually.
Updating another skill's data alone does not repeat a completed description
comparison.

Older description records identified the full `automation.cases` approval
and omitted per-skill validation. On re-enrollment under the same policy,
SkillCraft can link a completed comparison to its individual automation
dataset while the previous approval is still available. If the approval
is missing or cannot prove the original inputs, including per-skill
validation, SkillCraft keeps the history without crediting a new dataset.
A fresh review may compare the currently approved inputs once.

Quality review uses approved per-skill train and holdout datasets or
`automation.cases.<skill>`. Configure evaluation harnesses and their profiles
separately from the optimizer route and profile. Audit records the comparison
before any editing. Improve mode may propose a revision only with a reproduced
training failure tied to the comparison or a new approved training case witness.
Scheduled and periodic Improve share a record of the training evidence each
has processed. Whichever finishes first, the other skips the same finding.
When a review resumes, Improve checks that the original evidence is still
eligible. It skips a stale request if another queue handled the correction or
if the turn is now linked to a holdout. The journal retains the observation.
A different correction or artifact remains eligible. When legacy Hermes
feedback IDs coincide across profiles, a truncated excerpt cannot confirm a
match. Improve keeps that observation eligible. New observations can
refresh the estimate while Improve reuses the saved proposal for the same
version, comparison settings and training problems. A change to a reproduced
problem can justify another proposal. An interrupted review keeps the key
that identifies its original proposal and candidate across an upgrade.
Holdout cases are withheld from the optimizer. Acceptance requires a holdout gain
and protected checks across configured targets; publication also requires
`auto_apply` and the existing publication checks. Automatic audit and candidate A/B run only with `ab_before_apply: true`.
When publication requires A/B and it is disabled, the candidate remains a draft.
Ordinary Reflect checks continue without A/B.
Inspect the review HTML report under
`state/periodic-reviews/<id>/report.html` and the per-harness quality HTML/JSON
reports for outcomes and incomplete checks.
The [problem overview](continuous-outcomes.md#following-a-repair) in that
report links the original version to its job, decision, published repair
and subsequent checks. Inspect the waiting list for unmet requirements.

When an evidence review also handles a confirmed problem,
`reflect_queue.eligible` counts eligible feedback observations. The delivery
counters count distinct active jobs after grouping the evidence.
Two new corrections combined into one job count as one
`enqueued` and zero `duplicates`. A suspended job that resumes counts as
enqueued. A job that was already pending at the start of the review counts
once as a duplicate. The review keeps the selected repairs' initial queue IDs
and states in its local cohort so a restart uses the same starting point.
An ordinary delivery can proceed while a repair waits for
evidence. In that case `repair_status` and `reason` describe the repair
separately from the overall queue status.

### Learning when to select a skill

New automatic enrollments enable `automation.continuous_learning.optimize_description`
with Reflect and periodic improve mode. Local enrolled skills can qualify even
without a previous SkillCraft publication. This automatic comparison requires
`ab_before_apply: true`, approved training cases and an independent holdout.
The worker checks the source version and protects held-out inputs. A skill with
`auto_apply: false` can qualify for an owner decision without a write.
Each isolated native catalog exposes the skill header with a fixed message
after it. This measures the decision to open a skill without giving that
runner the procedure or the package's scripts.

For Codex, run `codex features list` in the project using the same profile.
If `omit_skill_descriptions` is true, the client can list a skill's complete
description through `skills/list` while omitting it from the model's context.
The worker reports `selection_descriptions_hidden`, skips model calls for this
opportunity and keeps it eligible for the next scheduled pass. If you want
descriptions visible, use `omit_skill_descriptions = false` under `[features]`
in that profile's `config.toml` and start a fresh session. This setting affects
the catalog as a whole and can increase context usage. SkillCraft leaves the
client profile unchanged. Missing or ambiguous feature information blocks
publication. The worker rechecks visibility before publishing.

The controlled Codex evaluation uses the same description visibility in every
arm and checks it before scoring. The isolated catalog is small. A real session
with a large catalog can still have different discovery limits. Confirm a change
on representative tasks using actual skill reads and answers.

With approved inputs, include `trigger_negatives` in both independent splits.
Strict mode requires these inputs, deterministic checks and matching expectations.
Quality A/B uses the full snapshots as text with execution disabled. Training
and holdout files must be independent, even when stored under different names.
The worker runs each query at least three
times per configured harness. A majority of misses on a training positive can
start the description optimizer. It gets training observations and at most
one retry after a failed training comparison. It adds a short activation cue
before the original description. The cue must fit in the remaining space
within 1024 characters and may use up to 280 characters. Other metadata and
the procedure stay unchanged.
The revised wording must win a majority on every positive, avoid every false
positive, preserve every case score and improve a held-out positive. Holdout
results never inform retries. Incomplete runs or a changed environment block
publication. With approved cases the worker also checks task quality and
protected results against both the previous version and a clean baseline.
The report binds protected cases to their approved split. Protected training
cases stay in the approved training set. Before the swap, the worker stores
each protected holdout under the verified version, including cases with a
shared or omitted group.

When resuming a pending write, SkillCraft verifies the saved review against
the same policy and snapshots. A valid older review without a text-only
marker gets a fresh text-only review before the swap.

If a wake ends after the description was installed, the same periodic review
checks the candidate, approved inputs, saved results and installed revision.
It finishes the catalog check without repeating selection, optimization,
quality evaluation or installation. A saved catalog confirmation must
match the installed path and version for each approved catalog client.
If the check ended before its result was saved, the worker checks the
catalog again. A saved confirmation needs no OpenCode runner. If that
runner is unavailable, an outstanding OpenCode catalog check waits.
A failed check restores the original revision when the usual
ownership checks allow it. Owner edits, pins and manual adoption prevent
automatic recovery. A finished publication can still need its report entry.
With `include_existing: false`, only a published skill can start selection.
The installed revision from that same review can finish confirmation after
the previous version ceases to be active.

The periodic report includes per-arm counts and resource usage. Publishing
requires current write approval, an independent text-only review of the diff and native
catalog confirmation. Pin a package or set `optimize_description` to `false`
to stop automatic description edits. See [Curator](continuous-outcomes.md) for
the separate mandatory checks before duplicate archival or consolidation.

## Session candidates

Ask SkillCraft in the current chat to review selected turns immediately, or to
create a draft from a recurring workflow or revise an existing skill from the
relevant feedback. For a review, select the turns that contain a correction,
user rule, or concrete confirmation. Route a finding to a proven skill used in
those turns, then to a matching existing skill in the enrolled scope, or to a
new skill if its name does not collide. Ambiguous attribution and read-only
skills are suggestions in preview. Keep a new draft outside the runtime's skill
catalog and give it the same name as its frontmatter. A finding without an
independent case can only produce a staged text-only draft awaiting checks.

Use the existing `stage`, `verify-now`, and `apply` commands below to save,
check, and publish a selected draft. A manual creation or revision uses the
task, inputs, positive and close negative triggers, and expected result from
the chat. Ask about consequential gaps before writing the draft. An explicit
request to install authorizes `apply` on that exact staged snapshot after its
checks. Include every linked resource in the package and report the candidate
ID, scope, and check status.

SkillCraft records `metadata.provenance: skillcraft` and a quoted UTC
`metadata.created_at` when it stages a new skill. It preserves author metadata
and respects an existing provenance value. For a skill marked
`metadata.provenance: skillcraft`, SkillCraft records the time it prepares a
revision as quoted UTC in `metadata.updated_at` in `SKILL.md`. This applies to
changes to any file in the skill, including scripts, references, and assets.
Edits outside SkillCraft and proposals with no substantive changes leave the
timestamp as it was. Publication installs the checked snapshot with its
original preparation time. Rollback restores the previous file and its
metadata. Use the Learning publication record to see when the revision was
applied. If apply reports `candidate_restage_required`, stage the proposal
again and repeat its checks to bind them to the new snapshot.

```sh
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" stage "$PWD" /path/to/drafts/meeting-actions
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" verify-now "$PWD" CANDIDATE_ID \
  --evals evals/meeting-actions.json --harness codex --model "$EXECUTOR_MODEL"
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" apply "$PWD" CANDIDATE_ID
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" rollback "$PWD" --candidate CANDIDATE_ID
```

For a revision, add `--source .agents/skills/meeting-actions` to the stage
command. The stage result contains the candidate ID, source and candidate hashes.
Verification writes the usual paired reports, including `report.html`, and
returns their location. An explicit `apply` can publish without a trusted A/B.
Executable changes also require approved isolated tests. Run `verify-now`
first when you want a fresh A/B.
Inside a recognized harness, `apply` verifies the published path and hash in
the native catalog and rolls back if that check fails. From a standalone
terminal, check the installed version in a fresh harness session. Candidate
rollback checks the published hash before restoring a revision or removing a
newly created skill.

A scheduled revision report's `candidate` path is a working tree, not a staged
candidate ID. To publish it manually, pass that path to `stage` with the
original skill as `--source`, then run `verify-now` and `apply` on the returned
candidate ID. A scheduled new-skill report already has a staged candidate ID.

## Scheduled Learning

### Automatic enrollment and curation

Codex CLI, OpenCode V2, and Hermes use the same enrolled Learning policy,
journal, eligibility rules, and publication checks. Their native event ingress
submits completed-turn evidence to the shared workflow. The selected harness
controls model execution under the shared policy.

For a new project or home scope, `enable` can create an automatic Learning
policy from the selected harness and model:

```sh
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" enable "$PWD" \
  --harness codex --model "MODEL#EFFORT"
hermes skillcraft enable "$PWD" --model "openai-codex:MODEL"
```

The preset selects all eligible skills and enables creation, improvement,
reflection, and automatic publication. It sets `ab_before_apply: false`, a
one-day interval, and a maximum of 10 candidates per batch. Existing
enrollments use their current approval for ordinary task Reflect after an
upgrade. Run `enable` after editing an authored policy to approve its new
values. If both selection and A/B are omitted, implicit local discovery
uses `ab_before_apply: false`. An explicit selection mode or a legacy source
list retains mandatory A/B when the flag is absent.

The Hermes preset enrolls the active profile alongside the shared scope and
enables automatic import. Select a named profile with `hermes -p PROFILE`
before `skillcraft enable`. On the shared Python CLI, `--harness hermes`
selects the profile from `SKILLCRAFT_HERMES_HOME`, `HERMES_HOME` or the default
Hermes home. Use `$HOME` to enroll the home scope.

For a new skill, Reflect requests a separate name, description and Markdown
body. SkillCraft quotes the metadata locally and checks that the values and
body survive parsing. Quotes, line breaks, Unicode and literal `#` signs in
the description need no extra model call.

An older response can contain a complete `SKILL.md`. Reflect can quote a
single plain description containing a colon followed by a space when the
header has just the exact name and description in that order. It retains
the original response for diagnosis. A duplicate key, a possible inline
comment in a plain description or a block whose final newline would change
when stamped stays in review. Supply an explicit quoted description to
resolve the ambiguity. Replaying a completed item reuses its recorded result.
Recovery still requires the exact original request. If an upgrade changes
the request schema before a response is recorded as a lesson, the worker
reports an interrupted attempt and does not send the request again.

Every staged candidate first passes a common deterministic preflight before
any evaluation call: standard skill format, an in-scope writable target with no
name collision, an intact snapshot, and a current source/version hash. If any
check fails, SkillCraft records a preview with the reason and makes zero
evaluation calls. This preflight applies in both strict A/B mode and the
no-A/B mode.

With `ab_before_apply: false`, scheduled Reflect also considers ordinary completed
tasks from the enrolled journal. It groups related requests within and across
sessions, even for topics without configured cases. When available, the previous exchange from the same
session and skill version helps interpret short corrections. Neither exchange
grants new permissions. No special phrasing or topic list is required.
For a Codex-only project task, a name found only in private Hermes or
OpenCode directories under Home does not establish coverage in Codex.
It remains reserved against name collisions. Used skills, enrolled sources
and visible aliases keep their normal coverage checks.

When Project Reflect scans the catalog, it checks Project and Home. An
unverified skill ID stays reserved against creation. Reflect withholds its
instructions and keeps other verified names usable. If a root or Hermes
category cannot be listed, any name could conflict. That scan supplies no
skill bodies or editable targets and cannot authorize creation. An absent
optional root is normal. Each scan checks again, even for pinned sources.

The check covers the roots visible to the task at scan time. For Hermes,
Project Reflect uses the task's active profile or the default Hermes root.
It can miss a [separately configured Home profile](https://github.com/pnpwin/skillcraft/issues/225)
or a [conflict introduced after the scan](https://github.com/pnpwin/skillcraft/issues/224).
Explicit owner corrections to an exact linked source follow the separate
[linked publication](linked-publication.md) checks.

When multiple skills cover a proposed task revision, Reflect can run one
additional comparison. It asks which single skill owns the missing procedure.
A direct revision needs a unique exact passage from an eligible skill.
Related tools can remain context. A genuine conflict or unresolved choice
stays under review. An inferred Home rule goes to its owner for assessment.

For an unbound task group, the first comparison may see a name without
the skill body. If the proposal cites verified examples and names one
eligible local skill in `matches`, Reflect can look up that skill once
and ask for a fresh decision. In either draft, `name` can be empty or
repeat the same exact skill name. Repeating one name in the first list
still identifies one target. A fresh edit must list the target exactly
once. A different name, a new skill body or resource changes cannot use
this lookup. The comparison can cost one additional request to the
approved text-only model. The model sees the
original tasks and the complete sanitized instructions. It must decide
whether to skip, flag a conflict or quote one unique passage for
replacement. It never receives the unverified edit as an instruction.

Reflect checks the file identity, ownership and current permission before
including the body. It binds the fresh proposal to the checked version.
The initial task catalog, focused comparisons and extra pages withhold
instructions that quote a complete approved holdout fixture, even inside
a larger example. A missing comparison cannot justify creating a new skill.
Before sending the first task comparison or a follow-up, including after
a wait, Reflect rechecks the selected tasks and prepared text against the
current permissions and protected examples. This includes any appended
script and reference text and the approved holdout file hashes, even for
short tasks. Hermes profiles also check the shared protected examples.
For selected Goal results, Reflect checks the current Home policy and
the identity and size of each contributing transcript through this step.
If another writer commits or a file changes during verification, Reflect
can repeat the local check once. If the inputs remain unstable or are no
longer eligible, the request stops before dispatch. A request that never
started uses no attempt. A later denial during a retry or reconnect
preserves the earlier admission. These checks also apply when choosing
between skills.
If the comparison fails, the first suggestion cannot change the skill.
The lesson can distinguish missing context, an unverified version,
ambiguous ownership, policy and filesystem restrictions in
`task_target_issue`. Existing review, application and A/B rules still apply.
This lookup cannot turn a linked or bundled skill into a local target.

For ordinary tasks the catalog can read a relevant SKILL.md up to 160,000
bytes. A long file needs a closed metadata header within its first 8,192
bytes. Complete sanitized bodies share a 192,000-byte JSON budget per
comparison. A focused comparison can recover a body omitted from a full
catalog budget. It cannot raise the file or request limits. Independent text
review of a long skill can receive the complete source and an exact
replacement with character offsets, within a 256,000-byte request. The
review still covers the full change. These limits do not grant edit rights.

#### Checking the rest of the catalog

For an ordinary task with no recorded skill, Reflect prioritizes named
skills and relevant descriptions. If a proposal with checked examples
names no match, an incomplete first request cannot justify a new skill.
With `reconsider_on_new_evidence`, Reflect checks the remaining names and
omitted local instructions in text-only pages of up to 80 names. Each page
keeps the same evidence, model permissions and body limits. Reflect splits
a page before sending if the whole request would exceed 256,000 bytes.
This does not enroll other skills or grant access to personal or linked
instructions.

Existing coverage ends the search. An exact edit to one eligible local
skill follows the ordinary revision checks, even when creation is disabled.
With creation enabled and improvement disabled, comparison can still
read an enrolled local skill. It cannot turn that comparison into an edit.
Creation needs a confirmed absence of matches on every remaining page.
Each confirmation must preserve the proposed name, rule, condition and
cited sources. A paraphrase stays open for review.
Conflicting answers, unavailable local instructions or changed versions
during comparison leave the draft for review. A quote retry cannot start
another search.

Each additional page uses a separate model reservation. When the budget
is full, the batch waits. SQLite stores version fingerprints for the checked
entries. On resumption Reflect verifies the original request and evidence,
then compares new, changed and remaining entries. Before a page is sent,
the runner rechecks the approved inputs, including protected examples.
The batch reports page usage under `catalog-coverage`.

#### Checking task examples

Learning keeps a separate record of each delivered turn. For ordinary
conversation, identical answers to one input under one skill version take
one comparison slot. Different answers can be compared together. The
`same_input_as` field points to a task ID in that comparison. Cite the
best supported outcome once. Neither answer length nor arrival order
establishes success. After a skip, reconsidering a different answer to
that input requires continuous Learning and `reconsider_on_new_evidence`.
The original review and its input stay intact.

For a task draft, cite each source ID once and supply exactly one example
per source. Include a short verbatim input and result. A skip or conflict
can have an empty examples array. A skip records `nothing_to_save` without
spending a repair attempt. It can report existing coverage, missing independent
evidence, an unverified result or a lack of reusable steps. Unknown reasons
receive a generic message to avoid copying private text. A draft with no examples records
`needs_review` before staging. An eligible text suggestion may receive
one fresh comparison under the existing quote retry rules below.
SkillCraft never fills the missing quotes from the proposed rule.

For directly inspectable work, one example can support a narrow procedure
in `SKILL.md`. A separate model request sees the task and selected result
without the proposed skill. It checks the work against the inputs or constraints,
including the prior defect and demonstrated repair for a correction. Quotes
must match the source. A second review checks the exact diff. A table, chart
labels, slide text or a calculation can supply evidence in any language.
A link or a claim that a file was checked cannot establish its contents.
If the independent examiner returns `insufficient`, an existing draft
stays `staged`. Check `verification_status` and `verification_reason`
for the missing support. Only an applied version indicates installation.
For a proposed Home rule, local details or protected examples stop the
transfer before the vocabulary check. When a term falls outside the owner
skill's vocabulary, use shared terms only if they preserve the exact scope.
Keep the rule in the project when generalizing would change its meaning.
This route does not inspect arbitrary files. A reported result still needs
independent corroboration for a private draft and cannot publish on its own.
Copying the same status report across different requests cannot establish
repeated success. A claim of recurrence needs independent inputs.
A retry or continuation counts once. In multi-turn comparisons, Reflect and
the reviewer see local session numbers without the original session IDs.
A shared session can contain independent jobs. Different chats can continue
one job. Treat a turn as a follow-up only when the evidence links it to the
same work. Leave uncertain links unresolved.
One-off requests, existing guidance and
unresolved attempts get a reason for skipping. An earlier skipped example can
support a new similar task. For new eligible tasks, SkillCraft keeps complete
sanitized requests and answers for Reflect. The shared journal previews stay
short. A pending request is discarded on cancellation, exclusion or a superseding
Codex request. New submissions also clear pending texts older than seven days.
Longer messages can increase storage, model input and token use.
Redaction is best effort. Sensitive text may reach the configured provider.
Reflect uses only paired messages. Older incomplete previews still need a
captured requirement or checked result and cannot be restored from a preview.
For checked files the verified condition determines what can be learned.
If the full independent review exceeds its input budget, publication stops.
A new independent example can support another review. Recoverable errors allow one focused retry.
For an explicit retry of a saved suggestion, see the command below.

Codex capture, Desktop recovery and history import skip the known Desktop
request for a suggested next message. Its header and follow-up instructions
identify the template. An exact copy sent by a user is indistinguishable
when the client supplies no origin metadata. Existing journal rows stay intact.

For `codex exec`, a timed-out inventory or journal write at Submit or Stop
can leave a missing pair or a pending request. A later hook in the same
session, including `exec resume`, can fill the gap once. The live Submit
must first verify the enrolled project, profile, rollout and top-level
turn. The hook keeps a digest binding that reservation to the prompt in
its existing session state. Only a timeout marks the request for retry.
Recovery requires unchanged approval, a single matching typed request,
the same workspace and a final answer confirmed by the native terminal
event. A partial long prompt also needs its complete retained text.
Recovery records text only. It gives no credit for tools, skill reads
or feedback. When approval, linkage or completion cannot be verified,
the gap remains. A timeout during the initial verification alone does
not authorize a scan of previous CLI requests.

In an enrolled Desktop project, `SessionStart`, `UserPromptSubmit` and
eligible `Stop` callbacks can reconcile missed text pairs in the same live
session. Only Submit reserves the current turn for direct capture. A late
or empty Stop and a session restart can recover an already completed turn
even when the callback names that turn. A matching Stop saves its direct
evidence first and retries an incomplete Submit scan. If the Stop sees Goal
creation in the current turn, it checks that relationship before offering the
ordinary answer for review. Large transcripts
resume in slices on later callbacks. Recovery
checks the local profile, project, native thread, identifiers, completion
and enrollment time. It skips ambiguous turns and scopes with exclusions.
For a voice-origin Desktop thread or a turn in a moved workspace, the original
rollout stays with the thread. Recovery requires a root composer turn, matching
`user.text` metadata and a native working directory for that turn. Each
workspace needs its own approval before the turn starts. When the start is
given only to the second, a start in the same second as a new approval may be
skipped as `timestamps_unverified` in these threads. For example, after
moving a thread from A to B and back to A, the recovered B turns belong to B.
Nested directories follow the usual enrollment rules. A repository inside
another repository can have its own managed approval without a local policy file.
If a subdirectory inherits its parent's policy, a live Stop can verify that
turn in the subdirectory. That inheritance alone cannot recover older turns
in the subdirectory after a missed Stop.
If an older hook recorded the turn under a different project, a surviving
capture receipt prevents a second copy. No other journal is searched or
changed. Resume callbacks or new turns can recover missing pairs in their
own project.

With capture only or a different background runner, live Desktop hooks can
check workspace changes in the current session. Ordinary live capture still
works in an unchanged project. A move, including a return to the opening
project, requires verified recovery. These checks do not enable text import.

On Submit, a verified foreground request can pause background work for its
provider before its text is eligible. Only timing and routing metadata are
needed for that pause. A matching Stop or a verified terminal event releases
it. The same timing rule covers a native voice start.

For a moved or voice-origin Desktop turn, the SQLite entry binds the
working directory relative to the project root to that turn's approval.
Both the owning timer and other workers check the directory's current
policy before looking for a terminal event in the session file. A local
opt-out or a new project at that directory releases only the original
hold. A temporary policy read error defers the check. If an older entry
lacks the working directory, the hold can still end on Stop, a new boot
or timeout, without consulting the session file.

When the journal is busy, Desktop Submit can reserve the provider in the
existing private scheduler registration without waiting for the writer.
If the scan returns no receipt on Submit or Stop, the hook makes one
bounded attempt to set or clear just that signal. Both paths check the
live turn and workspace.
The entry holds the session and turn IDs, relative workspace, a reference
to the rollout, approval and timing metadata and a provider digest.
It contains no prompt or reply and adds no attempt or latency sample.
Stop clears that turn's entry. If a duplicate Submit took both paths,
the next check can also see the matching reply receipt in the journal
without reading message text. A verified end, changed approval, new boot
or the usual time limit ends its effect even without Stop. A dry run leaves
the registry unchanged. The timer checks for new or finished turns before
each admission. It can reuse an empty result from an unchanged journal
within that pass. Workers always check again before calling a model.
If the registry stays unavailable, a start or release can still be missed.

In these threads, recovery skips audio and other non-composer input, generated
requests, and turns whose workspace, attribution or original timestamps cannot
be verified. The bounded
capture log reports skip reasons with counts and omits the request content and
native identifiers. Existing journal rows stay intact.

Recovery cannot restore attachments, tool results, skill use or feedback verdicts.
Opening a thread alone may deliver no callback. With no trusted callback,
use explicit recovery. A recovered pair can enter task planning, but does
not by itself start a worker or count as a new live exchange.
Recovered links use native turn order for new observations. Recovery does
not retroactively change already materialized evidence or regrade old lessons.

#### Codex Goals and resumptions

In an enrolled project, Learning can follow a Goal created during an active,
top-level Codex turn. The native rollout must contain one typed owner request
and an in-turn Goal creation event for the same objective. The Goal update
alone cannot grant permission. A Goal set outside the original turn, an agent
report, and inherited text in a fork cannot establish this link. The owner's
turn must finish successfully and the saved request must match the objective.

Goal continuations keep the original request's Learning identity. A native
pause or completion plus a matching terminal result makes the latest result
eligible for the existing Reflect queue. A Goal can finish in the original
turn. Its final answer must match the turn ID and the terminal message,
even when the two records arrive in separate scans.

If the original pair is missing, recovery records the CLI or Desktop client
verified from the rollout. This text-only record carries no skill reads, tool
calls or verdict. A later receipt can add reads and actions once for the
same turn and complete answer. A CLI receipt must identify the same client.
A conflicting client or a masked answer cannot supply evidence. At the
700-character preview limit, both clients require a specific matching client
and an exact match against the complete answer already retained with
permission. A preview alone is insufficient. Older Desktop receipts without
a specific client remain eligible only for shorter answers. Recovery leaves
existing attempts and their original client labels unchanged.

The idle scheduler can observe the terminal record after Stop without waiting
for another prompt. It uses only rollouts already associated with the enrolled
project and profile. An active Goal, an interrupted turn, a clear event or an
unread change to the rollout holds the result out of review. Reflect still
checks the result before drawing a lesson. The usual foreground priority,
model budget, A/B and publication permissions apply. Learning requires full
task capture for this path. It withholds checkpoints over 65,536 characters.

After waiting for the journal, Learning checks the current project and Home
rules before reading a saved answer or opening its rollout. It checks the
selected results again under the journal writer lock before recording a task,
including any result quoted in a follow-up. If a reader blocks the automatic
queue claim at commit, the worker rechecks permission on each retry. A denied
commit leaves the claim pending. The checkpoint and earlier messages remain
available for a later eligible review.

A checkpoint and a later final answer count as one task. An unchanged result
uses the same review receipt. A changed answer can receive its own review
without counting as independent success. Only a new user request can supply
feedback. When the preceding result remains eligible, a correction can refer
to that result.

Persistent effort uses the same capture rules. Reloading a linked Goal in the
same enrolled session preserves its original request and attempt. On upgrade,
the next trusted callback can replay the approved portion of that rollout
with the same identity. A standalone interruption or app-update resume with a new
native turn ID and no link to an owner request supplies no Goal evidence.
The normal prompt and response path still applies to an explicit new request.
Historical recovery does not infer a Goal link for older archived turns.

Preview a specific Desktop rollout under the current profile’s `sessions` or
`archived_sessions` directory. Supply the project that owned the selected turns
and their native identifiers, including for a thread that opened elsewhere.
Repeat `--turn` for up to 128 distinct turns from the same session.

```sh
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" recover-codex "$PWD" \
  --transcript "$ROLLOUT_PATH" --session "$SESSION_ID" --turn "$TURN_ID"
```

Add `--save` to store eligible missing text locally. An incomplete selection
fails before writing. Repeating a saved selection adds no duplicates. Recovery
does not start a model or publish. Later runs can send the recovered
text to the configured model provider. Redaction is best effort. Use only
turns approved for that scope and provider. See `codex_capture` in `status` and the bounded local diagnostic log
under `$PLUGIN_DATA/learning-capture/diagnostics.jsonl` for hook outcomes.
If Codex reports `python_3_14_required`, the selected Python is too old.
Older records can contain `python_3_11_required`. A missing or unverifiable
interpreter in an explicit environment gives `python_unavailable`.
For `python_requirement_unavailable`, reinstall the plugin to restore its packaged `.env`.
Use the [setup commands](configuration.md#choose-an-operating-mode) to create a
fresh virtual environment with Python 3.14.0 or newer. If you set
`SKILLCRAFT_VENV`, the app uses that environment exclusively. Restart the
app and retry with a new turn. See [Python runtime](configuration.md#python-runtime)
for the model notice and client-specific limits.

The existing `reflect`, `auto_apply` and applicable `create` or `improve`
permissions govern publication. Two independent tasks with matching checks on
different input data can produce a new text skill or a revision to SKILL.md,
a reference or a script. Replays of the same data count once, including
renamed or reordered inputs. Holdouts, overlapping tool events and already
attributed repair episodes cannot supply a second success. A separate model
request reviews the exact diff and supporting checks. Script review is static.

SkillCraft can reuse a successful native artifact check from approved training
data. For a task without configured cases, it can also independently check
the final JSON for an unambiguous bounded request with an attributable native
write. For a single-input `jq` transformation, compact output (`-c` or
`--compact-output`) uses the same content check as formatted output.
Supported operations are distinct scalar values from rows matching one exact
field value, and the complete row with the greatest numeric value in each
group, with an unambiguous winner. The checker recomputes the expected result
from the captured input. One such verified transformation can support a
narrow local SKILL.md change after independent review of the exact change.
It establishes the output property only. The reviewer must reject broader
triggers, inferred commands and unsupported exceptions. Replacing the result
file invalidates the proof. A single file check cannot authorize a script,
reference, linked patch or transfer from a project to Home. An early wake
dedicated to a pair still requires independent inputs. The ordinary pass
can consider the single transformation.

Learning recognizes complete English and Russian requests that identify the
source, operation, and destination. Extra conditions it cannot interpret
prevent confirmation. A failed transformation followed by a verified write
on the same input counts once. In Hermes, a matching sequence of local
`read_file` and `write_file` receipts can also establish the write. The
reported destination and hash of the written contents must match the final
file. A read receipt identifies a path. SkillCraft independently recomputes
the result from the full input, even if the agent saw only some lines.
Parallel reads can finish in any order before a write. Missing or
conflicting receipts and concurrent writes cannot confirm a result.
If a checked result arrives after a turn was reviewed, Learning retains the
earlier decision and records the new evidence separately. Withdrawing a
checked result does not turn it back into an unverified example.

When a request mentions a skill, Learning can also recognize one standalone
Python invocation of the bundled `quick_validate.py` or a byte-identical project
copy on a project skill. The event identifies the file to inspect. It does
not attest the Python environment or its imports. A complete native response
is required. Learning checks the
current SKILL.md metadata independently. The native result must agree with the
file, including the SHA-256 digest for JSON output. Plain output requires a
matching verdict and recommendations. Both forms require reliable timing and
a file unchanged since the check. The same procedure body under another
name counts once. The result supports metadata advice only. It cannot prove
that a script works, a plugin loaded or the whole task succeeded. Historical
turns without the original start record cannot acquire this evidence later.

For locally verified file and metadata results, Reflect and the reviewer see
input numbers scoped to the comparison. They can distinguish inputs with the
same description without receiving their hashes. A generated description is
marked as a checked condition. It conveys no user permission. Distinct inputs
still require independent tasks and a useful common step.

A named `unittest` assertion failure followed by a pass in the same turn can
support a private draft. A self-report or command exit alone also leaves a
private proposal. A later checked pair can be reviewed on its own evidence.
The journal links the source turns, native proof hashes and versions. `model_inference`
identifies an inferred lesson. `benefit: unmeasured` means that a later A/B
on independent tasks is needed to tell whether behavior improved.

For explicit teaching with `ab_before_apply: false` and `auto_apply: true`, SkillCraft can publish a
text-only draft rendered directly from the owner's complete quoted instruction,
including its restrictions. Incomplete excerpts and instructions mixed with
ambiguous requests about the current chat reply stay in preview. For a
revision, it can append one explicit addition, such as “Also include the
date”, to the exact version used in the cited chat. Instructions that remove,
replace, or limit existing behavior, and ambiguous revisions, stay in preview.
The candidate is compared with the same deterministic rendering
before writing. A free-form proposal based on this teaching alone stays in
preview when it differs from the authorized rendering. Revisions with
protected behavior cases require A/B. A pending related correction or an
unresolved contradiction holds publication. When
`auto_apply` is false, reflection can prepare a draft but cannot publish it.
Successful no-A/B publication is recorded as `applied_checked` with A/B skipped.
Reflect can also propose changes to an enrolled skill's editable scripts and
publish them through the shared static review path described above.

Strict mode (`ab_before_apply: true`, including the legacy fallback) stages an early lesson and waits for the due batch. Scheduled evaluation
requires approved independent cases and configured natural selection checks.
A/B and selection checks use the same frozen candidate snapshot. Publication
also requires `auto_apply: true`. Before writing,
SkillCraft rechecks the approved policy and current hashes, then writes to the
exact native skill catalog path and verifies that path and content hash. A
mismatch restores the previous content atomically. Rollback data is retained
for interrupted publication recovery. The worker reports the candidate as active
after confirming the native path and hash. When `ab_before_apply` is false,
ordinary scheduled text creation and revision save drafts with `A/B: skipped`.

An already loaded OpenCode Location can retain its previous skill catalog
after publication. If a new chat reports that the skill is missing, reload
the Location when appropriate and wait for its catalog to show the expected
path before retrying the chat.

To draft and apply one confirmed lesson immediately, use its topic from
`status`:

```sh
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" work "$PWD" \
  --reflect-topic TOPIC
```

This focused pass reviews one pending topic under the enrolled policy and does
not move the next scheduled batch. It applies only when `auto_apply` is
enabled and the lesson qualifies for the checked path. Under a strict policy it
saves the draft for the scheduled A/B or a separate `verify-now` request.
Find available topics and action history in `status`.

To reconsider one unresolved ordinary task suggestion after a coverage fix,
supply its original full `lesson_id` from the saved batch report.

```sh
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" work "$PWD" --retry-lesson ID
```

The original lesson must have `needs_review`, a rule, a condition and
current task evidence. An eligible quote retry can request missing
examples for a single local text edit or, when the catalog was empty,
the same named creation. The retry must extract the quotes from the
original tasks and pass all the usual checks. Multiple matches on that
retry leave the decision unresolved without another model comparison.
Automatic recovery requires
`reconsider_on_new_evidence`, the early attempt budget and existing
approval. Existing candidates, contradictory rules, private test
diagnostics and changes in approval or source eligibility stop this command.
The worker checks the same original task group under the current policy.
It treats the previous suggestion as an unverified hint. It cannot redirect
an edit to a different skill or change the proposed name. The original decision
stays in the journal. A separate result records `retry_of` when Reflect
extracts a lesson. A completed retry uses the same identity on subsequent
calls and leaves the regular deadline unchanged.

If a retry stopped at the local portable-text filter before a project review,
its own ID can be used once to recheck the identical rule and condition after
a vocabulary fix. This requires an exact match to the original single-target
model response, including the evidence. It keeps both prior decisions and requires the same
project and Home checks. A rejected project or Home review cannot be retried
this way. The term IP is allowed, but addresses and numeric literals are not.

Review curator recommendations before changing the active skill set. `curate`
reports local inventory, duplicate signals, pins, and archive eligibility.
Use `pin` to keep the selected package at its current path. A Curator pin
prevents automatic revisions, regression rollback and archival of that
source. It is separate from selecting a path with `skills.<name>.source`.
The pin follows the exact native package even when a parent project
selects it directly or another project points to it through a linked skill.
Observations and audits can continue. Scheduled Improve leaves the evidence
available. A periodic improvement with a reproducible training problem can
report `pinned`. A pin added during verification blocks the automatic write.
Use `unpin` to allow a later pass under the current policy, or apply a
specific candidate manually with its usual checks.
When a pin is added after the directory exchange, SkillCraft must still
finish the native catalog check or restore an unverified replacement.

Archiving requires an
explicit command and accepts only unpinned, non-symlinked
packages in supported local skill roots with provenance showing that SkillCraft
created and applied the skill. An explicitly enrolled skill stays in the policy
while its package is archived. Restore it by archive ID to make it available again:

```sh
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" curate "$PWD"
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" pin "$PWD" SKILL_ID --source .agents/skills/SKILL_ID
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" unpin "$PWD" SKILL_ID
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" archive "$PWD" SKILL_ID --source .agents/skills/SKILL_ID
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" restore "$PWD" ARCHIVE_ID
```

Add an `automation` block to the enrolled Learning policy. For example, this
project discovers eligible skills, drafts new skills or revisions, and prepares
reports for review. Apply the revised configuration with the same `enable`
command used for initial enrollment.
An older enrollment with no automation approval keeps collecting the session
journal. Run `enable` again when `status` reports `approval_required` to start
scheduled model work.

```json
{
  "schema_version": 1,
  "enabled": true,
  "selection": "all",
  "sources": ["sessions", "evals"],
  "automation": {
    "create": true,
    "improve": true,
    "reflect": true,
    "auto_apply": false,
    "interval_days": 1,
    "max_candidates_per_batch": 10,
    "harnesses": {"codex": {"model": "<model available in your Codex profile>"}}
  }
}
```

Set `scope` to `home` in the policy under your home directory to use the same
actions there. Project boundaries and enrollment still apply. For Hermes,
enroll the local profile and enable its shared-journal auto-import.
Project discovery in Hermes 1.0.4 looks for a Git root trusted by that
profile. With discovery enabled, Hermes can load skills from that root's
`.agents/skills` and `.hermes/skills`. A plain directory or an untrusted
repository will not expose those project skills. Home discovery of
`~/.agents/skills` uses the profile's own settings. Importing history
does not change project trust or add skill directories to other clients.

Set `automation.reflect` to `true` in an authored policy to review completed
turns in the enrolled project or home scope. The automatic preset enables it.
Enable `create` or `improve` to allow the corresponding drafts. When the batch
is due it takes precedence. Otherwise a new eligible correction, explicit
user rule, or verified concrete outcome can wake the worker for one lesson.
A scope can start 100 early attempts in a rolling 24-hour window. Each lesson
receives one early review. Transient retries also use reservations. Excess lessons stay available to the batch.
SkillCraft routes a finding to a skill proven in the turn, a matching skill in
scope, or a new skill when its name is available.
Before sending evidence, the worker excludes observations matching approved
holdout cases by ID, prompt, or case family. It uses the explicit optimizer
profile for a bound skill when one is configured.
Use a specific instruction such as “Запомни: всегда сохраняй порядок строк в
еженедельной сводке” to teach a reusable rule. A plain acknowledgement or a tool
exit status stays in the journal and uses zero early model attempts.
To draft immediately, ask SkillCraft to create or
improve a skill from the selected turns.
Ambiguous attribution and read-only targets are shown as suggestions in
`preview`. Without independent cases, the draft can wait for approval and
evaluation. The checked publication path for eligible explicit text rules is
available when `ab_before_apply` is false.

Add `trigger_negatives` to an approved holdout case to test nearby requests
where the skill should stay inactive in each configured harness. Its value is a
list of prompts, such as a definition question that previously loaded the
skill. These prompts are used only for natural selection checks. The selection
checks reuse the quality evaluation's repeat count when explicit probes are
provided. Any incorrect load, missed load, or incomplete check blocks automatic
publication. Approved datasets without negative prompts retain the one-repeat
glossary check.

#### Selection examples from session checks

For scheduled creation and text revision using confirmed session checks, SkillCraft
can build two fictional requests from the first independent holdout. The
original positive remains required. In place of the glossary question,
the runner tries a direct request and a nearby request outside the procedure.
All three run once per approved harness and count as **one** evidence group.
This adds one execution per harness when a pair is available. The comparison
budget and permission checks still apply. The original quality checks, input
files and protected cases stay unchanged.

For example, one request asks for a CSV action list from fictional meeting
notes. The other asks which item in the same notes was already completed.
The new requests use only a recognized operation, language, file format and
invented data. The original approved task and its files are still used by
the evaluator. The skill author receives neither the held-out task nor its
variations. A single observed task cannot supply both training and holdout.

The local generator supports simple English and Russian requests for file
exports, date sorting, duplicate handling, summaries, meeting tables and
explicit requests for action lists. For sorting, the request must clearly
ask to sort dates or use date as the sole key. Sorting by name while
retaining a date column keeps the original check without a fictional date sort.
This is a conservative check for simple English and Russian requests. If a
retained attribute is unfamiliar, an explicit field or column name makes it
clearer. Unrecognized clauses leave the original example in place.
Several checks can describe one output. A file format alone does not establish
which procedure to use. The generator can abstain on conflicting instructions,
conditions it cannot represent, incomplete text or ambiguous outputs. It can
also miss a specific constraint, so the original positive remains essential.
If there is no pair, the existing selection checks still apply. Explicit
negative prompts take precedence. Script revisions retain their separate
text-only comparison. No separate planning model is used. The probes check
skill selection. They cannot establish a quality gain.

Approve separate train and holdout datasets for the draft's skill name through
`automation.cases` or the existing per-skill settings, then run `enable` again.
When due, the worker evaluates the saved candidate without generating another
draft. To check it immediately, use `verify-now` with independent cases. The
`lessons` section of `preview` links the source turns, candidate, batch IDs and
verification. The batch resource reports count reflection and evaluation when
each runs.

#### Resuming after login

Standard mode runs the built-in idle timer while its process survives.
On macOS the first trusted local plugin session offers autonomous mode in
a separate system dialog. Codex CLI and local Codex in Desktop share the
same choice with OpenCode V2 and Hermes. The dialog requires a signed-in
GUI session. Closing it, choosing **Use standard mode** or letting it time
out keeps the timer. A later client launch will retry an unavailable dialog.

**Enable autonomous mode** installs one optional LaunchAgent and waits for
its first successful scheduler check. The installer stores the decision and
installation identities privately under the user's Application Support
directory. A verified existing agent counts as an earlier opt-in. The choice
never changes scope permissions, enables A/B or authorizes new publications.
Standalone users can switch modes with the commands below. No settings
file needs editing.

Use a trusted installation with a stable Python 3.14.0 or newer. Inspect
the [Learning permissions](configuration.md#learning-permissions) first.
Installation can immediately start already due work in any eligible
registered scope, including model calls or authorized publication.

Check this project's permissions and preview due work across all registered
scopes before installing the agent.

```bash
python3 "$SKILLCRAFT/scripts/learning.py" status "$PROJECT"
python3 "$SKILLCRAFT/scripts/learning.py" scheduler-tick --dry-run
```

To opt in later or repair an installation, install the agent and check its status.

```bash
python3 "$SKILLCRAFT/scripts/learning.py" scheduler-agent install
python3 "$SKILLCRAFT/scripts/learning.py" scheduler-agent status
```

Check both `installed` and `active`. The job
`org.skillcraft.learning.scheduler` uses a private snapshot under
`~/Library/Application Support/SkillCraft/Scheduler` and a plist in
`~/Library/LaunchAgents`. A standalone verifier checks the snapshot digest
before each scheduled invocation. A modified snapshot blocks startup.
The first trusted launch of an updated plugin checks the private copy.
The helper checks the active Codex cache registration, the OpenCode Home Git
package and settings, or the owner-controlled Hermes profile. A project copy
cannot opt in. Each client's first trusted profile supplies its updates.
An alternate profile cannot silently replace the shared runtime. An older
pinned client cannot downgrade a newer release. A failed replacement
restores the previous verified job when possible. The job starts at login
and checks every minute. It can recheck deferred work between regular passes.
During sleep or logout, work waits in the journal. The job uses a minimal
environment without shell-only credentials. Check the provider login in
each enrolled profile before relying on unattended work.

After a Codex Marketplace update, review the updated hooks in **Hooks**.
Start a new session and send its first message. A resume after restarting
the client can also deliver `SessionStart`. An already open conversation
can continue without this event. Updating the cache or accepting the
hooks alone does not run the installer. The installed job can notify you
once when an enabled, previously registered Codex package disappears and
a newer package replaces it. This check never executes the replacement.
Two versions can coexist in the cache even when the older release remains
selected. In that case the job waits for trusted activation. Use status
from the updated package to check for drift even without a notification.
Jobs predating this notification need a trusted client launch first.

Run `scheduler-agent status` **from the updated package**. Compare
`refresh.installed_version` with `refresh.running_version`. An active job
can still be running an earlier release. For `activation_required`, open
the updated client as described above. For `refresh_failed`, check the
previous copy, review due work and use the install and status commands
above from the trusted, updated copy. Check for `active: true`, a recent
successful tick and `refresh.stage: current`. A pinned sibling can report
`newer_running`. Do not install an older copy to repair that difference.

The shared job can update and run Codex and Hermes work without Node.js.
OpenCode needs Node.js 22 or later. Its plugin installs the runner dependencies.
For a standalone copy use
`npm ci --ignore-scripts --prefix "$SKILLCRAFT/scripts/opencode-runner"`.
The installer looks for Node.js in the Homebrew and system binary directories.
It checks the locally installed esbuild and runtime dependencies against
the packaged digests before building the runner. The snapshot records the
resolved Node path and hash. The verifier covers the bundle and the Node
record. If the recorded path disappears, the worker can use an identical
executable from a trusted system location after checking the version and
the bundle. A different executable needs a trusted plugin launch or an
explicit `scheduler-agent install`. The installer verifies the executable's
location, ownership, permissions and version, then loads the bundle without
sending a request to OpenCode.

Check `opencode.available` separately from `active` in `scheduler-agent status`.
A refresh can keep a verified bundle with matching sources, manifest,
lockfile and integrity data. The snapshot excludes `node_modules`.
If the runner changed, SkillCraft can also use dependencies from a
previously verified OpenCode installation still registered at the same
Git target in its profile. After changing a pin or upgrading an older
installation record that lacks the pin, open OpenCode to confirm the new
target. The new runner's lockfile and integrity checks apply to every
dependency. An incompatible dependency set is skipped.
If OpenCode is unavailable, install Node.js 22+ first, update the OpenCode
plugin with its locked dependencies to the same or a newer release and
open it. On a standalone installation, run `scheduler-agent install` again
after installing the dependencies. Check for `opencode.available: true`.
The shared job continues serving other clients during this recovery.
An automatic item waiting for the local runner reports `opencode_unavailable`.
It keeps its place without charging an unsent call. Other items can finish.
The next eligible pass retries the unfinished work. If Node disappears
after a revision has already sent an A/B request, SkillCraft keeps the
draft and partial results for review instead of repeating the request.
OpenCode also needs its authenticated service to be discoverable at login.
The LaunchAgent does not sign in or start that service.

Enrollment and native scheduling register eligible scopes in
`~/.local/share/skillcraft/scheduler/registry.json`. Existing scopes join
on their next native event or renewed enrollment. There is no disk scan.
The registry stores canonical paths, profile identity and scheduling
metadata. Treat its paths and diagnostic output as private. Each pass
reloads the approval, checks journal identity, deadlines, quiet time and
locks, and defers busy scopes. A journal with no activity timestamp waits
one idle interval after first observation. The idle clock follows live messages,
including a verified current Desktop Stop and a new Hermes completion in an
auto-importing profile. Desktop scans, history imports, copies of Hermes
pairs and duplicate deliveries leave the clock unchanged. The scheduler
stores two sequence numbers, the journal maximum and the last live position.
It treats older journals without this metadata conservatively. In scheduler
status, `last_message_seq` can trail the journal after recovery or exceed its
maximum after an excluded turn. Removing the prompt clears its content while
preserving the fact that the user was active.

A trusted native activation that includes Home also checks its shared
schedule, even when the project has no lesson for Home. Codex and Hermes
can include Home in a project inventory. OpenCode uses the independent
[Home activation](#automatic-learning-after-activation) above. A project
inventory alone cannot opt OpenCode into Home.

For an approved Home, activation restores a missing registration and can
restart the standard timer for an existing journal. It preserves the
journal, the last Home activity time and any existing retry deadline.
It copies no project messages and grants no additional permissions.
A disabled, stale or unreadable Home approval cannot authorize the repair.
Managed profiles must match their enrollment even before a model is known.

The registry retains the shared Home retry deadline and failure count
separately from its scheduling entry. Losing only that entry preserves an
active wait recorded by this version. Removing the whole registry or losing
a legacy entry before its wait was saved leaves only journal deadlines
available. Avoid deleting the registry to repair a missing entry.

Use `python3 "$SKILLCRAFT/scripts/learning.py" status "$HOME"` to check the
shared Home schedule. For `not_registered`, open a fresh turn in a trusted
client with Home active, then check status again. For
`policy_unavailable_or_disabled`, check the Home policy, permissions and
approval first. A dry run only inspects scopes already in the registry.

When a project directory disappears, the scheduler reports `project_missing`
on the first observation and `project_suspended` on subsequent misses. It
checks again after 1, 2, 5, 10 and then every 15 minutes while the shared
scheduler runs. Between checks it skips scheduled work for that project.
A foreground demand check can still notice the first returning prompt.
When the same directory returns, renewed enrollment cancels the wait.
Otherwise the next due pass rechecks the project and its permissions.

Learning checks the registered project directory before using its history,
including on the first native event and when the scheduler is disabled.
A replacement at the same path pauses Learning with
`project_confirmation_required`. Returning the original identified directory
resumes normal checks automatically. Older project enrollments without a
saved identity need one confirmation per journal on upgrade. The same
applies if you lose the registry. Home does not need confirmation.

For an upgrade or a restored copy, verify that this is the same project and run
`python3 scripts/learning.py confirm-project /absolute/path/to/project` from
the skill directory. This reconnects the shared journal at that path.
To reconnect a Hermes profile journal, run the command separately with
`--hermes-home /absolute/profile` before `confirm-project`.
Confirmation leaves approvals unchanged and starts no work. For a
different project, use another path and leave the old history disconnected.

The check uses device and inode numbers plus creation time when available.
It cannot recognize replacement of the contents inside the original directory
or distinguish reused inode numbers on filesystems without creation times.

The original SQLite journal, queued work and worker retry deadline stay
in place. No directory is moved or copied. A missing journal, an unreadable
directory, a missing Hermes profile and a disabled policy keep their own
handling. With only per-project idle timers, the next native event or an
explicit `scheduler-tick` can resume checks.

A worker launched by the scheduler checks the journal again at startup.
If a live message arrived during launch,
the worker leaves the task pending and reports `idle_wait` without using a
model attempt. A later retry deadline takes precedence. Periodic Review runs in the
shared scope. Hermes profile tasks keep separate journals.

Use `scheduler-tick` for one live pass, including on other supported
platforms where `scheduler-agent status` reports `supported: false`.
A dry run never starts a worker or records the start of an idle interval.
Run a live pass to establish the first observation when activity has no
timestamp. For a live SQLite WAL a dry run can return
`live_wal_read_only_snapshot_unavailable` to avoid changing shared memory
or reporting stale rows. A nonempty rollback journal or a concurrent change
to the database can yield `live_journal_read_only_snapshot_unavailable`.
Retry the preview after local writes finish. In `status PATH` inspect `scheduler` for the
last check, start and completion, oldest task age, next deadline, retry
time, reason and last worker result. Resolve `authorization_required` in
the enrolled provider profile. If Codex has no configured login when
Reflect checks the profile, the after-turn task stays pending. No model
attempt is charged for this check. Once the login is available, the next
eligible pass can resume the task. If a call already started, its attempt
still counts even if a retry cannot sign in.

With `retry_transient_errors` enabled, a scheduled Reflect item that
could not start because the login was missing stays in its original batch.
It needs no separate after-turn entry. The scheduler checks again after
15 minutes and the required idle period. A native completion cannot start
that retry early. The journal stores the deadline with the item, so it
survives an interruption before the worker reports to the scheduler.
Each failed scheduled login check starts another wait. A missing login
on an after-turn task alone does not
delay the next native completion. Reflect rechecks the approved inputs
and permissions before resuming the item. Other items can finish during
the first pass. With retries disabled, the normal schedule still applies.

Background Reflect reports `service_unavailable` if OpenCode service
discovery returns no endpoint or if the Codex CLI version check times out
or receives a termination signal before App Server starts. For OpenCode,
start the service in the enrolled profile. For Codex, check that
`codex --version` completes in the approved environment.
An after-turn task that has not reached the model stays pending without
using an attempt. With `retry_transient_errors` enabled, the scheduler
backs off and resumes unfinished work after the idle interval. With
retries disabled, wait for the ordinary schedule or run a manual review.
A failed attempt that already reached the model still counts. Other preflight
failures, including an invalid version response, a missing executable,
denied access or incompatible service configuration, keep their own
diagnostic and do not trigger this recovery path.

With `retry_transient_errors` enabled, a confirmed Codex transport failure
can trigger up to two retries within the current run. Check the batch
outcome as well as the queue. A `done` queue item can have a `blocked`
batch after the last attempt. Restoring connectivity does not replay a
closed batch. When the after-turn queue reports
`budget_wait`, the next deadline includes the first release of an attempt
in the existing rolling window. Other eligible work can run sooner.
A started worker is only a handoff.
Check the batch and publication receipts before counting a success.

An empty scheduled Hermes scan advances its next deadline without
creating a batch. Separately approved assessments can still run on that
scheduled pass. When an early entry has no remaining evidence, only
that entry is retired. Later entries retain their own queue positions.

If authorization changes during publication, the scheduler can restore the
previous state of a verified, unfinished automatic change. A recovery pass
cannot start new work under a revoked policy. If the operation cannot be
attributed safely or the target has changed, `publication_recovery_blocked`
requires inspection of the original journal and target. Preserve both until
the interrupted operation has been reconciled.

For a connected Hermes profile, the scheduler checks both approval files.
A missing approval or a valid fingerprint for a different policy can
confirm withdrawal. A temporary read error or a partial fingerprint in
either file leaves the operation pending, even if the other approval is
missing. This also applies to the read-only preview. Before undoing a task
publication or a scheduled creation, the scheduler checks again under the
target and candidate locks. A revision rollback also checks approval
under the directory exchange lock. If approval has returned, the next
eligible pass can resume ordinary work. An active idle timer retries a
temporary read failure or a busy recovery worker on its normal interval.

For a scheduled revision of a local skill, the worker checks the owner's
approval again after native catalog verification. If the worker stops
midway, the scheduler checks the original journal entry, approval record
and directory exchange. This also covers disabling automatic publication
for one skill or excluding it while other skills remain eligible.
Recovery restores the previous tree only when the installed directory,
contents and permissions still match the recorded change. A manual
replacement with identical bytes still requires inspection.
If you excluded that skill or disabled its automatic publication, a
manual edit can stay under review while other authorized work runs.
Check `publication_recovery` as well as the scheduler's dispatch status.
An ambiguous linked publication keeps its recovery marker for inspection.

A dry run can report `live_wal_read_only_snapshot_unavailable` while
SQLite has committed changes in its write-ahead log. A regular tick can
read those changes without waiting for a checkpoint. Preserve the journal
and its sidecar files.

While eligible journals exist, a detached timer watches the opted-in
agent without taking a journal lock in standby. A missing job, a failed
exit, an invalid snapshot or three missed minute checks trigger fallback.
The shared timer and timers restarted by agent removal use the same
minimal HOME and PATH as the login job. They do not inherit client
credentials or profile overrides. If the saved scheduler mode is unreadable
or its directory permissions are unsafe, the standard timer stays off.
Python model runners keep the scheduler's isolated startup settings.
SkillCraft sends a macOS notification once per outage. A healthy agent
resumes scheduling under the same worker locks. If the private copy is
damaged, the timer can resume from an independent private copy with the
same verified digest, without loading the mutable plugin cache. This copy
does not register another login job. If no trusted copy remains, SkillCraft warns and
stops, even if a new client event arrives. Repair the installation from
a trusted copy or explicitly switch to standard mode.
macOS notification settings can hide a warning. Use `scheduler-agent status`
to check availability and the reported reason.

The private job checks the installations registered by trusted plugin launches
even when no journals are due. It checks OpenCode Home and Codex
registrations because package caches can outlive an uninstall. After consecutive
checks find no remaining installation, **Remove agent** unloads the job and
deletes its plist. **Keep agent** leaves it installed. A fresh registration
before confirmation cancels removal. Disabled plugins that are still installed
do not count as removed.

To switch back at any time, run `python3 "$SKILLCRAFT/scripts/learning.py" scheduler-agent remove`.
Removal unloads the job and removes its plist. It preserves journals,
registry entries and runtime snapshots that workers may still use.
The command rearms timers for eligible journals. Later plugin launches respect that choice.

#### Interactive use of a shared provider

Before starting a due worker, SkillCraft checks live prompt receipts in
registered journals for this local user. Each source needs current enrollment,
capture, background scheduling and request tracking. The check uses timing
receipts, numeric workload counts and the Codex terminal metadata described
below. It never imports another project's messages or runs a model.
Delivery of an old turn cannot reopen a live prompt. A terminal receipt,
cancellation or removal of the source prompt clears its signal.

If Codex CLI or Desktop misses Stop, SkillCraft can verify the exact turn
in the local rollout identified at live prompt submission. The private journal
keeps the start sequence, file timestamp, byte position and a digest bound
to the file, turn and approval. It stores no extra copy of the conversation.
A matching completion, failure, cancellation or interruption ends only that
hold, even when the answer cannot be recovered. Another project or a dry
run can see the end without writing. Only the source timer advances through
older records and removes a verified start and its reference. This check
creates no task result, lesson or latency measurement.

The timer, login job and automatic worker startup defer a competing launch.
Look for `foreground_active` and `resume_when: foreground_clear` in scheduler
status. The next check can run as soon as the foreground clears and the
existing idle, retry, permission and budget rules allow it. The timer varies
its retry delay to find gaps between recurring requests. Projects waiting
for users in the same pass share a retry time. The login job uses its one
extra check at that time and includes any other retries already due. An
earlier slot check may therefore wait until the shared check.
An explicit `scheduler-tick` still checks once. A hold spends no attempt.
Capture continues, and a call
already in progress can finish. A manual command is separate from this
automatic wake-up check.

Turning off the scheduler disables timer wake-ups. A native event can
still start an approved automatic worker. Without a timer the worker
waits in place at dispatch, including for a Project to Home transfer.
It checks eligible registered peers and its own journal when capture
and request tracking are authorized. This local check does not register
the journal for other projects to read. A worker that exits cannot rely
on a disabled timer to restart it.

After an ordinary batch, an automatic worker checks enrollment before
scanning the queue and taking a follow-up task or an eligible lesson retry.
It checks again after waiting for the batch lock and before saving the
claim, even when the evidence is gone and the task would normally close.
If a SQLite lock delays a queue read or commit, the worker rechecks
approval before retrying within the original SQLite timeout.
A missing or unreadable approval preserves the previous result and leaves
unclaimed work pending. A connected Hermes profile needs both approvals.
When approval returns, the next eligible wake can resume the same entry.
With the timer off, this still requires a new wake.

An automatic worker checks again before preparing a run and when the
native client is ready to send. This covers the next item, retries, judges
and evaluation calls. During a hold the worker keeps its journal's worker
lock, releases the database writer and rechecks the live signal and
approval. No new user input is required to continue. A client that has
already received permission to submit can finish, even if a new prompt
arrives immediately afterwards. This local handoff cannot control provider
scheduling or cancel work already submitted.

When a project routes an inferred lesson to Home, the Home worker records
the approved lesson in its own queue before checking for competing turns.
An automatic transfer arms the approved Home schedule if necessary. A
macOS login job serves the registry in its own home directory. A separate
client home uses its standard timer even when that login job is active.
If the approved scheduler is unavailable, Home retains the lesson and the
next project completion can retry the handoff. An unavailable autonomous
installation does not authorize starting a standard timer.
After a competing turn, the timer can pick up the queue once Home is idle.
With `drain_queue: false`, the receiving worker waits at dispatch instead.
A service failure stops further submissions in that pass. If retries are
enabled, the timer can resume that specific transfer after the retry deadline
even with queue draining off. This does not enroll other pending imports.
With draining off, a saved schedule can recover a completed response for
a separate Home transfer. Any new review of that draft stays with its
original queue entry. An interrupted, unconfirmed swap is rolled back.
Explicit history imports keep their manual execution path.

With scheduling enabled, use `status.scheduler.dispatch_state` to distinguish a waiting worker from
a deferred worker start. `foreground_active` means a potentially competing
turn is open. `foreground_unavailable` means a consistent check was not
possible. `resumed` means the hold ended. `stopped` means the wait ended
without clearance. The last wait duration is in milliseconds. Consult the
batch result to see whether a call actually ran.

If a registered path, approval marker or journal becomes temporarily
unreadable, automatic calls wait even when the provider is known. A failed
read cannot establish which route is busy. The next check verifies approval
before reading the open turns again.
Restoring access alone does not clear a competing turn. For a persistent
hold, check the registered scopes and restore read access to their journals.
Removed, unsafe, incompatible and withdrawn peers do not supply timing data
or keep other workers waiting.

If a registered directory contains a symbolic link loop, or a file replaces
a parent directory of the project or profile, `scheduler-tick` reports
`scope_or_journal_invalid`. It skips that scope and preserves the registration,
retry deadline and failure count. Restore the original directory and use
`scheduler-tick --dry-run` to check eligibility. Idle time and active turns
still apply.
A standard idle timer exits if it loses the original project, profile
or timer lock before it can check the journal. A later tick can inspect
the restored scope. Worker launch failures still use the normal retry delay.

The attempt budget is checked again at admission. If the last slot went
to another task, the item stays pending until budget returns. An eligible
worker can restart an unsubmitted client and continue a pending retry
with its original retry number. It checks the input and previous failure
before doing so. A scheduled revision can resume before its first validation
if the source, evidence, approval and evaluation inputs still match.
An ambiguous optimizer result or an issued validation
requires the existing recovery checks. A hold never grants comparison or
publication permission.

When available, Codex supplies the provider from the matching session
header and OpenCode from the turn's native model. If Hermes omits the
provider at turn start, the optional `pre_api_request` hook can identify it
before the first response. Only an existing open turn can be updated.
A background Codex thread can resolve its provider only after launch.
Inside a running worker, local thread setup can proceed when all live
routes are known. The client must still obtain clearance on the resolved
provider or wait for every live turn if the route remains unknown.
At wake-up an unknown provider may share any resource. Distinct known
provider IDs can run independently. A worker can process multiple items, so
the scheduler considers the providers of its enrolled skills, judges and
optimizers before launch. Equal IDs are treated as shared across
projects and models. Different aliases for a single endpoint may conceal
contention. A tick also checks held worker locks before allowing another
worker for the same provider.

#### Reading a blocked Reflect result

In `status`, check `automation.report.trigger` for the latest batch.
An `after_turn` trigger records its queue ID, queue status and the number
of local after-turn attempts charged to that batch. A scheduled batch has
no trigger in that queue. A `done` queue entry or item means that the
worker finished handling it. Check `items[].result.status` for the outcome
and `items[].result.candidate.model_failure` for model failures. The
scheduler's retry time is a worker check, not a promise to resend a lesson.

| Failure | Next decision |
| --- | --- |
| `waiting_for_native_model` | Complete a turn with the enrolled client. Check the managed model list. |
| `no_approved_model` or `no_common_model` | Restore the approved skill or model. For a connected Hermes profile, verify both approvals. |
| Preflight failed before dispatch | Follow the local reason. Login and service waits use the existing retry policy. |
| `interrupted`, an unusable response, an exhausted failure or `unknown` | Inspect the local batch and model history. No automatic replay of this unresolved input. |

`retry` describes eligibility. With `after_approval` or `when_available`,
ordinary evidence can return on an eligible schedule once the problem is
resolved. The worker rechecks scope, inputs and permissions. A separate
pending trigger can run sooner. With `review_required`, do not infer
that a new model selection will retry this work. Successful items in the
same batch keep their results.

`dispatch` records a confirmed send, confirmed non-dispatch or uncertainty.
A local attempt alone cannot establish a provider charge. For a confirmed
non-dispatch, `provider_charge` is `none`. Otherwise it stays `unknown`.
An empty response or a failed event without a specific code cannot
establish an outage or a login failure.

For a structured Codex Reflect request, the runner watches for sustained
blank output after text has begun. It requests an interrupt when at least
256 consecutive empty or whitespace-only text events for that turn span
at least 20 seconds. New nonblank text resets the count. Silence and a
quick burst of indentation do not qualify. A terminal already received
takes precedence. An unusually long run of valid JSON whitespace can
also meet both conditions. The runner cannot predict what would follow.

If the runner stops the stream, `run.json` records `interrupted` and
`blank_output`. The timing receipt records local cancellation. Inspect the
batch and the provider history. A late answer cannot supply a lesson, and
the local stop does not prove that the provider stopped or charged nothing.

#### Recovering an interrupted Reflect call

The next eligible worker checks current approval and resumes the original
batch, even if another batch is due. It can reuse a response once the worker
has finalized `run.json`. The lesson, request, model, runner and response
must still match. An interrupted target selection leaves the original
suggestion for review if the worker cannot verify the follow-up answer.

An answer alone, a native client's preliminary receipt or an older request
without the lesson ID cannot establish a match. Reflect reports `blocked`
for that item and keeps any existing charge. It does not send the request
again, even after re-enrollment or a change of model. The journal keeps
the interruption with the batch without treating the answer as a lesson.
Check the batch in `status`. Compare the run ID in
`request.json` and `run.json`, then check the provider's history before
deciding whether to start new work. Leave the saved files in place.
If approval was withdrawn, restore it only if the work is still wanted.

#### How the scheduler chooses a start time

The default is one automatic call on a potentially shared provider. Local
history can raise that limit to two for a known route. SkillCraft checks the
latest comparable interactive work during an actual background call against
at least three separate, uncontended turns. It matches the client, model,
clock source and approximate input, output and tool counts. It compares
completion time and, when available during contention, time to first text.
For Codex, a [clock check](continuous-outcomes.md#request-timing) must
align the live events with the background call. If Stop precedes the
terminal event, a timed final answer can be compared only with other
timed final answers from the same client.
It uses the median and the observed spread of those local samples. A single
overlap cannot establish that the background call caused a change.

The check uses up to 256 recent timing receipts per approved journal from
the current boot, within a 30-minute window. It counts mirrored timings once.
It needs a compatible clock and enough comparable data to allow two calls.
Missing or uncertain data keeps the conservative limit. The limit can
drop again without interrupting either call. The next submission then waits
for capacity. A private, temporary file lock per runner keeps an issued
call visible across worker exits. The next check retires abandoned slots.

If a comparable response slows down beyond the usual spread, the scheduler
keeps one slot and can delay new submissions by the extra latency, up to a
minute. Time since the slow response and time already spent waiting
reduce this delay. A faster response cannot cancel the remaining delay.
While the slowdown and its idle comparisons are still available, the
second slot requires three healthy turns under load for the same kind
of work. Each must start at or after the latest possible end of the slow
turn and of the previous counted turn, including clock uncertainty.
If the first text slowed down, each recovery turn must also measure
first text under load. Idle turns and different workloads cannot clear
the slowdown. If clock uncertainty or a missing provider ID makes the
last turn ambiguous, the limit stays at one. Recent throttling and
provider errors can hold the affected provider for a minute from the
failure. If either call's provider is unknown, the scheduler applies the
same pause because it cannot rule out a shared provider. Two known,
different providers remain independent. The pause also applies before a
retry even if the worker has yet to save the timing. A hold cannot
authorize a retry.

A timer gives priority to scopes that have already waited for capacity.
When wait and previous start times tie, a recorded message or pending task
takes precedence over registration order. A deferred scan keeps its turn.
If another timer holds the journal's timer lock, the current pass reports
`timer_busy`. Scheduler status keeps the last decision, its resume condition
and deadline. The queue keeps its original wait time until a timer can
inspect the work again.
Waiting never shortens the required quiet period after a new local message,
a provider failure deadline or a budget hold. An active user retains
priority. A timer can still miss a short idle gap.

#### Lifetime of live prompts

The signal uses the clock of the current boot. If the OS cannot identify
the boot, a local receipt timestamp bounds the hold. For an older start
without either clock, the private scheduler remembers when it first saw
the unresolved sequence. A dry run leaves this clock untouched. An
unverifiable terminal can delay work for up to six hours. This includes
older Codex starts without a file reference and a changed or unavailable
rollout. This expiry protects the queue after a crash. Scoped Desktop
reservations count elapsed time from the verified native start, capped
at the receipt time. Waiting for a lock or repeating Submit does not
restart the six hours.
An exceptionally long turn can outlive the hint. Collection that is disabled
or unavailable supplies no live receipt. The ordinary idle check still applies.

#### Batch timing

The scheduler persists `next_due_at` from the last batch start and
`interval_days`. The default is one day with Reflect and seven days
without it. Authored intervals take precedence. Periodic Review keeps its
separate schedule. After a full Reflect batch, up to two more batches can
run automatically in that interval, each with the same candidate limit.
An empty scan ends catch-up. Ordinary task selection rotates between recent
and older work. Inspect `automation.reflect_queue` in `status` for eligible
groups, waiting and deferred work, and remaining catch-up capacity.
An unavailable queue has unknown counts. For scopes enrolled in [continuous Learning](configuration.md#continuous-learning),
the idle timer can start due work between chats. The first batch is due when the schedule
is initialized. A fresh completed turn or accepted evaluation checks the deadline.
An explicit `work` checks it when no new event has arrived. An early lesson keeps
the next batch date. The due batch ranks candidates with approved independent
checks ahead of drafts awaiting cases and prioritizes reproducible defects.
When comparison is permitted for a new skill, the scheduler checks the
holdout against the same training observations and check values the author
will see. For an explicit dataset, link a confirmation to a training case
by its ID or matching group. Identical prompt text alone leaves the draft
waiting for linked evidence. The held-out task stays available
for evaluation. An existing draft still needs a check
independent of its full source history.
It uses the oldest available journal order as a tie-breaker, with a stable
source-local order for legacy records that share no timestamp.
`verify-now` evaluates a chosen candidate immediately. Each project or
home batch processes up to 10 candidates by default. Set
`max_candidates_per_batch` to any positive integer to override this limit.
Each batch combines eligible lessons into at most one candidate per skill. With one case, one harness, a pilot and three
repeats, creation runs the executor eight times and revision runs it twelve
times. Generation, judging and trigger checks add separate runs. The batch
summary and candidate reports include stage-by-stage usage, elapsed time and
provider-reported cost when available.
The worker reloads approval before starting each item and before each model
run, including A/B, judging and trigger checks. Stale items report
`approval_changed`. A revision that stopped before saving a verified proposal
reports `interrupted`, leaving later items and scheduled batches eligible.
Scheduled revisions edit `SKILL.md` and Markdown, text, or CSV files under
`references/` that the skill's `editable` patterns also allow.

Use [request timing](continuous-outcomes.md#request-timing) in the status
report for local queue wait, response times, incomplete runs and token costs.
Compare only groups with comparable routes and available event coverage.

Read [current_assessment](continuous-outcomes.md#current-assessment) in
`status` for a later estimate by source, version and client. A load can
have a checked outcome while the particular instruction remains unconfirmed.
The `follow_up` field summarizes the evidence for that version. See
[publication comparisons](continuous-outcomes.md#publication-comparisons)
for the checks that preceded publication and their resource measurements.
The [optional benefit judge](configuration.md#optional-benefit-judge)
requires its own permission and budgets. It never schedules a replay.

For promotion, confirmed feedback belongs to the previous completed turn.
The [turn journal](continuous-outcomes.md#turn-capture) can also revise an
earlier task when explicit feedback identifies its original completed turn
in the same session. The prior verdict remains available. A failed tool result
can explain where a task went wrong, and a successful repeat can corroborate a
recovery. A tool result by itself does not qualify an improvement. The journal
records tool identifiers and categorical outcomes, with bounded redacted chat
excerpts for opted-in scopes. Use `[skillcraft-topic:meeting-actions]` in the
task or feedback to group related prompts. Untagged grouping is conservative.
When a turn used multiple proven skills and no single attribution is available,
the observation stays out of the creation queue.

One confirmed result with an owner-approved deterministic check can queue
creation. One reproducible failure or correction can queue a revision. Cases
can come from one session, but repeated inputs count once. For `selection: all`,
discovered skills remain capture-only for ordinary per-skill revisions until
their train/holdout data, fixtures, harness settings, and approval are current.
Scheduled `automation.create` can use approved deterministic cases and draft a
new skill without an independent holdout; automatic publication waits for one.
A session-derived revision can use a verified defect as training and preserve
confirmed successes as protected checks. The optimizer receives training
evidence and checks only; holdout cases stay out of its request. Without an
independent holdout, a revision proposal can be saved while it waits for
independent checks.

For tool-generated artifacts, approve a deterministic train case and link a
task with `[skillcraft-case:case-id]`. On a completed turn, the observer
checks fresh files under `outputs/` (up to 8 MiB per file) and records the
result with input and artifact hashes. A tool status or a missing or unattributed file stays
diagnostic. To verify a recorded local artifact manually, run
`learning.py verify-artifact PROJECT HARNESS SESSION TURN --case CASE_ID`
with the journal's native session and turn IDs. Without hooks, run
`learning.py verify-artifact PROJECT --topic TOPIC --case CASE_ID` to record
a local proof without a session or skill-version attribution. A verified A/B
import can add version-bound evidence without session hooks.

For a local snapshot with no journal write, add `--inspect before` or
`--inspect after` to the standalone command. Use the same approved case for
both phases. Each successful inspection reports the policy, dataset, input
and output state hashes. Inspection accepts regular files up to 8 MiB each.
The output state covers checked files, including
missing files in the before phase. The after phase evaluates the checks and
returns the verdict in `passed`. The process exit code reports command
execution. Learning requires separate native attribution to learn from an
inspection.

For an ordinary task and an approved training case, set `"native_artifact": true`
on the case. The project approval can cover up to eight such cases. Learning
can select a case automatically when an eligible native terminal writes its
declared outputs from its approved local inputs and no other case matches the
output paths. Automatic selection recognizes a direct `jq FILTER INPUT > OUTPUT`
or a direct `cp INPUT OUTPUT`. Use the enrolled project as the terminal working
directory. A direct copy also needs the same input and output digest.

A later direct `jq -e` check can preserve the write evidence when it uses a
single-quoted filter, literal project paths, and no shell redirection or command
chaining. The check may use one `--slurpfile` input. Learning still uses the
approved check on the saved bytes to decide the outcome.

To choose a case explicitly from a tool, run the matching `--inspect before`
command, write the report, and run `--inspect after` as the final tool call.
Use the Learning observer's absolute Python interpreter with `-I -B` and the
absolute packaged `learning.py` path. A malformed explicit inspection blocks
automatic selection for that turn. A later unclassified tool call clears
earlier write attribution, including between the write and the after inspection.

Learning independently grades the saved report. The approved input must stay
the same, the checked outputs must change in content, and the turn must have an
exclusive artifact window and unambiguous tool order. Evidence for Reflect
contains the approved case, check results and native action summaries. A later
repair and a second independently checked input can qualify for the ordinary
Reflect queue.

### Discovering hypotheses from verified repairs

For an existing skill with Reflect and improvement enabled, one changed
artifact can establish that a failed check now passes on the same approved
input. When the check compares with a fixed expectation (`equals`,
`json_equals` or `json_multiset_equals`), Learning records a private
`needs_review` note in the journal. It keeps the evidence IDs, check type,
contract hash and a `next_check` for an independent input. The note omits
the expected value. This step uses no model and creates no rule or candidate.
A file's existence or the presence of a substring alone does not qualify.

When a verified repair fixes a single failed `json_multiset_matches_input`
check, the input and comparison must be unchanged and the checked output
must change. With Reflect and improvement enabled on the existing skill,
Learning can compare the precise check with its instructions. A matching
proposal records a private hypothesis in the journal with
`verified_repair_check`, the check type and contract hash. This review
can spend one Reflect attempt. It creates no candidate and starts no A/B.
It establishes neither a cause nor a recurring failure.

With Reflect and creation or improvement enabled, Learning can infer a lesson
without an explicit user correction. For a recurring procedure it groups independently checked
repair episodes for the same topic and check contract. Repeating the same
input in a new session still counts once. A tagged case also needs a confirmed
native writer for hypothesis discovery. A changed timestamp alone contributes
no evidence. The candidate stays private by default. To allow automatic
publication for a single topic and its same-named skill, set
`"experience_auto_apply": true` next to `"evals"` in the owner-approved
`automation.cases.<topic>.holdout` document and run the usual `enable` to
approve the changed bytes. Also enable `auto_apply` and the applicable
`create` or `improve` operation. The worker tests the exact candidate on the
approved independent input, requires a reproducible gain and passing protected
checks, then confirms the publication in the native catalog. This targeted A/B runs only when `ab_before_apply` is `true`.

An owner can settle a specific contradictory interpretation in the topic's
approved holdout document. Under `experience_resolved_conflicts`, map the
SHA-256 of the exact stored lesson JSON to the owner's written decision.
Reapprove the changed document. The original conflict remains in the journal
and unrelated or later conflicts still need review.

The local adapters and their journal run under the current user account.
Artifact evidence links the events reported by those adapters to checked files.
Only trusted local integrations should submit observations to Learning.

After confirmed interruption, the native adapters retire the affected artifact
window. Hermes uses its turn-end hook and retries an unfinished window before
recording a new prompt in that session.

To compare all rows with an approved JSON input, declare its destination in
`files` and add a `json_multiset_matches_input` check. `path` selects the output
array. `input.file` names the fixture destination and `input.path` selects its
array. An omitted path selects the entire JSON document. The check ignores row
order and preserves duplicate counts. It reports counts and a verdict. The
grader verifies the input bytes against the frozen digest before comparison.
Reflect also excludes evidence that repeats the complete selected row
multiset from an approved holdout. A copy with a different name, formatting
or row order remains protected. Reflect derives missing row hashes from the
approved dataset and fixture bytes, preserving existing approval records.
Skill catalog context and editable files supplied to Reflect and the revision
optimizers omit approved holdout paths, exact file copies, and JSON arrays
that reproduce a complete nonempty protected row multiset. The same row
projection used by the grader also recognizes report objects. Replacements
and independent diff review reject matches in changed files before submitting
them for review. Reflect checks both source and proposed skill instructions.
For a linked skill with a separate Learning policy at the source, the catalog
checks the owner's approval before including its text. A linked publication
grant cannot override that policy. If the source has no separate policy, an
exact publication grant can authorize the source snapshot. Without verified
access, the catalog withholds the instructions. Independent test execution
continues to receive its approved inputs. Periodic Review
and scheduled revisions exclude notes and derived cases from the affected
turn, including scheduled revisions with Reflect disabled.

```json
{
  "text": "The report preserves every source row",
  "type": "json_multiset_matches_input",
  "file": "report.json",
  "path": ["rows"],
  "input": {"file": "source.json", "path": ["records"]}
}
```

When an approved manifest already lists the expected combinations as arrays,
read that array directly. Set `row_fields` to the ordered report object keys
that correspond to the columns in each manifest row. Use JSON strings or
integers for the selected values. The check compares these values and their
counts. Additional report fields can carry metadata. A missing selected field,
invalid JSON, a duplicate JSON object key, or a changed combination fails the check.
An automation holdout with this check also protects its selected rows before
Reflect. When both automation splits declare this check, their complete row
multisets must differ. Changes in file names, row order, or metadata cannot
make identical schedules independent.

```json
{
  "text": "The report covers the scheduled runs",
  "type": "json_multiset_matches_input",
  "file": "run-index.json",
  "row_fields": ["case", "repeat", "arm"],
  "input": {"file": "manifest.json", "path": ["schedule"]}
}
```

Learning also looks for repeatable repairs in completed artifact tasks without
a request to remember them. It pairs an actual failed check with a later pass
on changed output for the same approved training input. A second verified input
with the same check family can come from the same chat or another chat in the
same scope. Retries and copies of the same input contribute one episode.
When the failed checks all compare report rows with approved inputs, Learning
compares the inputs behind those failed checks for independence. Changes to
inputs behind checks that already passed do not create another episode for
the same failed rows.
Manual proofs and reported tool success alone do not form episodes. Native
proofs grade and hash the same captured bytes. Older proofs that did not bind
those operations cannot start a hypothesis. Native
turns that register overlapping output paths in the same project cannot supply
artifact proof. A later turn can use the paths after the registered turns
finish. A lost terminal event can leave the affected paths blocked. A failed
registration can block proof for the whole project until that turn finishes.
The overlap check covers enrolled native turns in the shared project scope. Learning
keeps imported Hermes evidence tied to its source profile when linking actions
or pairing failures with repairs.

Learning can also learn from two independent tool recoveries within successful
report turns. It requires a completed native failure, a later successful
command targeting the same approved JSON output, and a passing check of the
captured artifact. The failed attempt and the direct alternate write must be
the final two recorded tool completions. A supported developer-tools
diagnostic is stored as a category with hashed event references. SkillCraft
discards raw commands and output for this proof. Unordered, overlapping, and
ambiguous actions do not qualify. The outcome of the report remains a pass.

For repeated repairs the configured Reflect optimizer uses one call to look for one testable
procedure in the verified failures, repairs and observed actions, and checks
the procedure against the existing skill. The draft must cite complete evidence
from at least two independent inputs. For a tool recovery, one source
observation links both commands and the passing check. The call uses the
existing Reflect attempt limit. The worker checks current policy and excludes
approved holdout material before sending evidence. A batch that already
started the separate discovery stage resumes its existing two-stage path.
An inferred rule can draft a private instruction change. A topic that opts in
can also draft a new text-only skill when no existing skill covers the task.
Script and reference
context is omitted for inferred rules. Reflect adds a scoped action before the
existing skill body and preserves the original instructions. The draft must retain the
hypothesis condition. If the reviewer omits that condition, Reflect records a
lesson for review without staging the edit. Another verified independent input can
start a new review after the previous cohort finishes. To check for improvement,
compare the current and proposed skill on independent inputs, verify each
required output with the same deterministic check, and check previously
successful behavior for regressions. Discovery never changes `ab_before_apply`.

When confirming a file result, optionally record a verifiable literal in a
separate feedback line. Use an output filename and the expected text. SkillCraft
compiles such literals to file checks on independent cases. A recognized
operation can also supply [selection examples](#selection-examples-from-session-checks).
Keep confidential information out of examples sent to a configured model.

```text
I verified it works.
[skillcraft-check:{"file":"actions.csv","contains":"Owner,Due"}]
```

Alternatively, set `automation.cases.<topic>.train` and `holdout` to
scope-relative quality evaluation files for creating a skill. List each deterministic check's `text` in the case's `expectations`.
Existing per-skill approved datasets also work for revisions. Keep independent holdout
prompts, fixtures, and expected results out of training input. The worker
records insufficient checks and leaves activation pending when it cannot verify
a candidate. On a qualified candidate, `auto_apply: true` authorizes publication
or replacement only inside the enrolled scope. Check the batch items and
candidate reports with `status` and `preview`.
