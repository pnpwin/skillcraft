# SkillCraft for Codex, OpenCode v2 and Hermes Agent

Create, evaluate, and refine agent skills and prompts through measured iterations.

SkillCraft combines an Agent Skills-compatible authoring workflow with a Python
evaluation toolkit for Codex and OpenCode and file-based A/B for Hermes on
macOS. Local Codex chats in the ChatGPT desktop app use the same skill and
evaluation scripts as Codex CLI. See the
[configuration reference](plugins/skillcraft/skills/skillcraft/references/configuration.md#harness-capabilities)
for supported combinations of paired evaluations, trigger testing, description optimization,
blind comparisons, and hash-bound packaging.

The standalone skill ID is `skillcraft`. See the
[Codex runner guide](plugins/skillcraft/skills/skillcraft/references/codex-runner.md#local-codex-in-the-chatgpt-desktop-app)
for setup and verification in a local ChatGPT desktop chat.

## Requirements

- Python **3.14.0 or newer** for Learning and evaluations. The skill includes a pure Python copy of PyYAML for installations
  without the optional virtual environment.
- For Codex, a CLI with the required App Server APIs, Git and an authorized model connection. See the
  [Codex runner guide](plugins/skillcraft/skills/skillcraft/references/codex-runner.md).
- For OpenCode, a server with the required V2 APIs, a configured model, and Node.js **22+**.
  The plugin package declares the runner dependencies. A standalone checkout uses the
  lockfile under `scripts/opencode-runner/`. The server and runner share absolute paths.
  See the [OpenCode runner guide](plugins/skillcraft/skills/skillcraft/references/opencode-runner.md).
- For Hermes file A/B, a local signed-in Hermes Chat CLI, macOS, and
  `/usr/bin/sandbox-exec`. See the
  [Hermes runner guide](plugins/skillcraft/skills/skillcraft/references/hermes-runner.md).

The [0.2.0 release notes](RELEASE.md#skillcraft-020) list the tested client
versions, results and upgrade steps. SkillCraft records the versions it
observes and checks the runtime interfaces it uses.

## Install and configure

The Git plugin contains the same `skillcraft` skill for all three harnesses.
Choose the installer for your harness. Authoring is available once the skill is
discovered. The standard Git installation follows the latest revision of
`main`. The installed plugin enables Learning for new eligible scopes as
you use them. Learning can use native model quota for Reflect and review, and
can publish new skills with built-in template scripts or reviewed custom code.
**Background A/B is off by default.** Set `automation.ab_before_apply` to
`true` for automated comparisons, including after publication. Operations that
require paired tests, such as selection optimization and consolidation, wait
while A/B is off. Existing explicit policies retain their settings. See
[Learning defaults and exclusions](plugins/skillcraft/skills/skillcraft/references/learning.md#automatic-learning-after-activation).

On macOS the first trusted plugin session offers **autonomous mode** once
per user. **Use standard mode** keeps the built-in timer. **Enable autonomous
mode** installs and verifies one optional login agent shared by all clients.
It can resume approved work without a new chat. The choice does not change
Learning permissions. SkillCraft refreshes its working copy when an updated
plugin starts, switches to the timer and warns you on failure, and offers
removal after the last registered installation disappears.
[Switch modes or check the agent](plugins/skillcraft/skills/skillcraft/references/learning.md#resuming-after-login)
without editing configuration files.

**Codex CLI or local Codex in ChatGPT desktop**

```sh
codex plugin marketplace add pnpwin/skillcraft --ref main
codex plugin add skillcraft@pnpwin
```

In Codex CLI, open `/hooks` and review SkillCraft’s five hooks. Trust
`SessionStart` to check for gaps when a Desktop session resumes.
In the desktop app, use the Hooks settings. The first ordinary turn in a
project then enrolls the project and Home. Use the same review after an update
changes the hooks.

Update with `codex plugin marketplace upgrade pnpwin`.

**OpenCode V2**

```sh
opencode plugin add 'github:pnpwin/skillcraft#main::path:plugins/skillcraft'
```

Update with:

```sh
opencode plugin update 'github:pnpwin/skillcraft#main::path:plugins/skillcraft'
```

When switching an existing installation from a pinned commit, set its Git
source to `#main::path:plugins/skillcraft` before running the update command.

The OpenCode package registers the same skill directory used by the Codex plugin.
The shared package declares Codex hooks in `.codex-plugin/plugin.json` and
the OpenCode entry points in `package.json`. The terminal shows the A/B and
model-quota notice on first plugin activation. The Desktop plugin supplies the
same notice when it loads in a window. On the first project turn, SkillCraft
also checks the Home Location on the same local OpenCode service. It activates
Home when the official Git package is active there and Home has a model.
For servers outside the locally registered service or other package sources,
open a session in the Home Location to activate it.

**Hermes Agent**

```sh
hermes plugins install 'pnpwin/skillcraft#plugins/skillcraft'
hermes plugins enable skillcraft
```

For an installation that follows the default Git branch, run
`hermes plugins update skillcraft`. Hermes reuses the recorded source,
including the plugin subdirectory.

To repair a branch-following installation made from the repository root:

```sh
hermes plugins install 'pnpwin/skillcraft#plugins/skillcraft' --force
hermes plugins doctor skillcraft
```

Keep the quoted `#plugins/skillcraft` fragment. It selects the directory with
`plugin.yaml`. Using `pnpwin/skillcraft` alone installs the repository root.

Run the update in the same Hermes profile. Its Learning journal lives outside
the plugin directory. If Learning is enrolled in the project, check it from
the project root with `hermes skillcraft status "$PWD"` before and after.

To return a pinned Hermes installation to branch updates, run
`hermes plugins remove skillcraft`, then use the installation and enable
commands above in the same profile.

Open the shared skill with `skill_view("skillcraft:skillcraft")`. Hermes supports
skill authoring and a [profile-local learning journal](plugins/skillcraft/skills/skillcraft/references/learning.md#local-hermes-chats).
For file-based quality A/B on macOS, install and sign in to the native Hermes
Chat CLI, then follow the [Hermes runner guide](plugins/skillcraft/skills/skillcraft/references/hermes-runner.md).

**Optional commit pins**

To reproduce a specific Git snapshot, use its full commit SHA when installing:

- Codex accepts `--ref COMMIT_SHA` on `codex plugin marketplace add`.
- OpenCode accepts `#COMMIT_SHA::path:plugins/skillcraft` in the Git source.
- Hermes accepts `--ref COMMIT_SHA` on
  `hermes plugins install 'pnpwin/skillcraft#plugins/skillcraft'`. Add
  `--force` when replacing an installed revision.

**Verify discovery**

Open a fresh local session. In Codex, check that `skillcraft@pnpwin` is enabled
and select `skillcraft:skillcraft` from the skill picker. In OpenCode, ask the agent to
load `skillcraft` with the `skill` tool. In Hermes, use the registered name
`skillcraft:skillcraft`. A successful check resolves the installed `SKILL.md`
and can open its linked `references/authoring-guide.md`. This check needs no
evaluation workspace or Learning enrollment.

**Standalone installation**

Copy the `plugins/skillcraft/skills/skillcraft/` directory from a checkout into
`<project>/.agents/skills/skillcraft/`. An exported `.skill` archive contains
the same standalone directory.

**Optional Python environment and standalone OpenCode runner**

The plugin declares `SKILLCRAFT_MIN_PYTHON=3.14.0` in its
[packaged .env](plugins/skillcraft/.env). CI runs the Python checks on that exact release.
The OpenCode Git plugin installs its Node dependencies with the package.

Codex CLI and local Codex in ChatGPT Desktop need `python3` on their launch path.
On macOS, the system Python 3.9 can start the hook and select a newer interpreter
for Learning. Desktop can find the default environment below without a shell export.
Hermes runs the plugin with its own Python.

To use a separate Python environment, set `SKILLCRAFT` to the absolute directory
containing `SKILL.md`. In a standalone installation this is typically
`$PWD/.agents/skills/skillcraft`.
Keep `SKILLCRAFT_VENV` at an absolute, writable path outside the skill directory
so plugin updates can replace the package without removing Python dependencies.
Use a fresh directory if the existing environment has an older Python.
The example selects the minimum supported series. You can substitute a newer Python.
Continue with dependency installation only if the version check succeeds.

```sh
export SKILLCRAFT_VENV="${SKILLCRAFT_VENV:-${XDG_DATA_HOME:-$HOME/.local/share}/skillcraft/venv}"
python3.14 -m venv "$SKILLCRAFT_VENV"
"$SKILLCRAFT_VENV/bin/python" -IB "$SKILLCRAFT/scripts/python_runtime.py"
"$SKILLCRAFT_VENV/bin/python" -m pip install -r "$SKILLCRAFT/requirements.txt"
npm --prefix "$SKILLCRAFT/scripts/opencode-runner" ci  # standalone OpenCode runner
```

If the selected interpreter fails the check, the collector pauses Learning.
On an eligible prompt it asks the model to explain the problem and the fix.
The user can continue the task. For a custom environment, set `SKILLCRAFT_VENV`
in the client process and restart it. For Hermes, update the host Python and restart Hermes.
See [interpreter selection and notification limits](plugins/skillcraft/skills/skillcraft/references/configuration.md#python-runtime).

The skill directory is named `skillcraft`, matching its frontmatter name.

Ask the agent to use **SkillCraft** for a recurring workflow:

> Use SkillCraft to turn our recurring meeting-note cleanup into a reusable skill.
> Preserve missing owners and deadlines rather than inventing them, and test the result.

The agent can also select SkillCraft naturally for relevant authoring, evaluation,
revision, or triggering requests. Instructions and guides for each workflow start at
[SKILL.md](plugins/skillcraft/skills/skillcraft/SKILL.md).

For a compact index of learning configuration, runner settings, environment
variables and evaluation/optimization CLI options, see the
[configuration reference](plugins/skillcraft/skills/skillcraft/references/configuration.md).
The [workflow diagrams](plugins/skillcraft/skills/skillcraft/references/workflows.md)
show how these options affect quality A/B, description optimization, and Learning.

**Choose your setup**

| Use | What to configure |
| --- | --- |
| Author a skill or prompt | Invoke `skillcraft` with the intended outcome and examples. |
| Run A/B on demand | Install evaluation dependencies, sign in to the selected runner, and choose the model, cases, and repeat count. See [runner settings](plugins/skillcraft/skills/skillcraft/references/configuration.md#runner-settings). |
| Collect feedback | Create `.skillcraft/learning.json` using the example below and enroll the project. For Codex sessions, review and trust the installed [Learning hooks](plugins/skillcraft/skills/skillcraft/references/learning.md). |
| Revisit an earlier correction | [Import selected local history](plugins/skillcraft/skills/skillcraft/references/learning.md#historical-dialogues) from Codex, OpenCode V2 or Hermes, with preview and a versioned JSON result. |
| Automatically create or improve skills | Enroll the project or home with the existing [`automation` settings](plugins/skillcraft/skills/skillcraft/references/configuration.md#scheduled-automation). |
| Revise a skill at Learning checkpoints | Without an `automation` block, configure a model and separate training and holdout cases for that skill. See [per-skill settings](plugins/skillcraft/skills/skillcraft/references/configuration.md#per-skill-settings). |

This example enrolls a local skill for feedback collection. Replace `example-skill`
with the directory name of a skill you want to track.

```json
{
  "schema_version": 1,
  "enabled": true,
  "sources": ["sessions", "evals"],
  "skills": {
    "example-skill": {
      "source": ".agents/skills/example-skill",
      "auto_apply": false
    }
  }
}
```

From the project root, approve the configuration with the SkillCraft virtualenv.

```sh
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" enable "$PWD"
```

For Hermes capture, also enroll the selected Hermes profile with
`hermes skillcraft enable "$PWD"`. See the [Learning guide](plugins/skillcraft/skills/skillcraft/references/learning.md)
for approval, status, and optional Hermes feedback forwarding.

## Workflow

In a chat, ask SkillCraft to create a skill from the relevant turns or improve an
existing skill from a correction. SkillCraft uses the conversation to identify the
task, triggers, expected result, and checks. It asks about consequential gaps and
saves the complete draft as a private candidate. Ask to **check now** for A/B or
**apply** to publish the chosen snapshot. “Create and install” requests both drafting
and publication in the chosen scope. See
[session candidates](plugins/skillcraft/skills/skillcraft/references/learning.md#session-candidates).

Learning collects feedback as turns finish in the enrolled project or home
scope. By default, `selection: "all"` discovers eligible local skills on
each call. If discovery is incomplete, Learning skips IDs whose unique
source it cannot verify. A legacy list of explicit sources stays closed. Check
`approved_skills` in Learning status for the current local targets.
Symlinks require separate permissions and never join this list.
A completed task with 10 tool calls, a correction or a repair
can trigger Reflect immediately. Each scope has 100 early reservations per rolling
24 hours. An idle timer can drain the queue after the chat closes. The optional
[macOS LaunchAgent](plugins/skillcraft/skills/skillcraft/references/learning.md#resuming-after-login)
checks for due work after login without waiting for another turn. Daily Reflect
reviews up to 10 candidates per batch with up to two catch-up batches. Existing
policies keep their explicit intervals and limits. Continuous Learning is on
by default for new Reflect enrollments. Set `"continuous_learning": false`
in `~/.config/skillcraft/learning-defaults.json` to turn it off for all
scopes while keeping ordinary Reflect. Earlier enrollments retain their
background permissions until the owner enables continuous processing.
Owners can [control capture, background work, comparisons and publication separately](plugins/skillcraft/skills/skillcraft/references/configuration.md#learning-permissions).
The [macOS test procedure](tests/macos_scheduler.md) covers sleep, login and removal.
See [continuous Learning](plugins/skillcraft/skills/skillcraft/references/configuration.md#continuous-learning)
for cross-session grouping, retries, linked proposals and version-level outcomes.
Use [turn coverage](plugins/skillcraft/skills/skillcraft/references/continuous-outcomes.md#turn-capture)
to see which loads, actions and results were observed before the next review.
[Selection diagnostics](plugins/skillcraft/skills/skillcraft/references/continuous-outcomes.md#selection-diagnostics)
flag possible missed or unwanted reads and show what the client revealed
about description visibility.
[Request timing](plugins/skillcraft/skills/skillcraft/references/continuous-outcomes.md#request-timing)
separates live turns from background attempts and shows which delays and
token counts each client reported.

To enroll with the automatic Learning preset, run `learning.py enable` with a
harness and model. It creates a policy only when one is missing. If a policy
already exists, edit it explicitly and run plain `enable` to approve the change.

```sh
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/learning.py" enable "$PWD" \
  --harness codex --model "MODEL#EFFORT"
hermes skillcraft enable "$PWD" --model "openai-codex:MODEL"
```

The Hermes command enrolls its active profile and forwards eligible verified
feedback and turn counts to the shared journal. Use `$HOME` as the scope for
home Learning.
The preset selects all eligible skills, enables creation, improvement, Reflect
and automatic publication, and sets `ab_before_apply: false`. Ordinary task
Reflect uses current approvals in existing enrollments. Codex CLI, OpenCode
v2, and Hermes capture evidence through their native hooks. An enrolled
Hermes profile runs ordinary task Reflect on its own journal with model
settings approved by both the project and the profile. `work "$PWD" --reflect-topic
TOPIC` reviews one pending lesson without moving the next batch date. Find topics
and remaining checks in `status` and `preview`.

With Reflect and Improve enabled, Home and project policies inherit periodic
Improve when `automation.periodic_review` is absent. This includes earlier
enrollments. The worker considers up to ten eligible skills daily, or every
seven days with A/B enabled. It considers hand-written skills too, respects
exclusions and requires evidence before proposing a change. The first
completed turn after the deadline wakes the worker.

Set `periodic_review.enabled` to `false` to disable the schedule, or set
`include_existing` to `false` inside the review policy to restrict its
improvement targets to SkillCraft publications. For built-in scopes use the
owner preferences file. For an authored policy edit the object under
`automation` and re-run `enable`. A policy with only these switches retains
the inherited schedule. Other custom objects default to audit mode, seven
days and three skills. Use `work "$PWD" --periodic-review-now` for an extra pass under
the same policy without moving the regular deadline. See
[periodic review](plugins/skillcraft/skills/skillcraft/references/learning.md#periodic-review).

With [separate permission](plugins/skillcraft/skills/skillcraft/references/configuration.md#follow-up-comparisons)
and `ab_before_apply: true`, the scheduler can compare a published skill,
its predecessor if available, and a control on a new text task. See the
[blind results](plugins/skillcraft/skills/skillcraft/references/continuous-outcomes.md#blind-comparisons).

Set `skills.<id>.protect_from_archive: true` to protect a skill from archival.
For Codex, check [skill description visibility](plugins/skillcraft/skills/skillcraft/references/learning.md#learning-when-to-select-a-skill)
before enabling automatic description improvements.

Use `curate`, `pin`, `unpin`, `archive`, and `restore` to manage eligible skills
in the enrolled scope. Archive is explicit and only accepts packages that meet
the curator's eligibility rules. Review those rules in `status` before archiving.

Reflect searches the used skill and the enrolled catalog before creating a new
skill. Preflight checks format, scope, collisions, and hashes. With
`ab_before_apply: false`, background Reflect reviews completed tasks from the
journal without pre-approved topic train/holdout cases. It checks existing
coverage first. The model can recognize an ordinary follow-up correction
using the preceding exchange. There is no required phrase or topic list.

A single inspectable result can support a narrow `SKILL.md` procedure.
An independent examiner checks the work against the request, then a separate
review checks the proposed edit. A link or claim alone cannot prove a result.
Two independent matching native checks on different inputs can also support
references or scripts. Verified repairs and persistent owner corrections
keep their existing paths. Publication needs `reflect`, `auto_apply` and
the applicable `create` or `improve` permission. Confirmed reuse alone leaves
benefit unmeasured. A protected case can require an explicit
`verify-now`. With
`ab_before_apply: true` (including the [legacy fallback](plugins/skillcraft/skills/skillcraft/references/configuration.md#scheduled-automation)), early drafts
wait for scheduled A/B. The due batch prioritizes reproducible cases and ready
independent holdouts and checks the same snapshot with native selection probes.
Publication verifies the native path and hash and rolls back a failed check.
`learning.py status` shows the schedule, queue, and resource report.
[Configuration and examples](plugins/skillcraft/skills/skillcraft/references/learning.md#scheduled-learning)

```mermaid
flowchart TD
    M["Manual request"] --> S["Private draft"]
    S --> V["Optional A/B on request"] --> X["Explicit apply"]
    S --> X
    PY{"Learning Python 3.14.0 or newer?"} -->|Yes| E["Completed turns and accepted evaluations"]
    PY -->|No| MSG["Pause Learning and ask the model to explain on a supported user prompt"]
    E --> J["Project, home or Hermes profile journal"]
    J --> D{"Batch due or checked task pair ready?"}
    D -->|Yes| R["Rank accumulated candidates"]
    D -->|"No, a new eligible lesson"| F["Review one lesson within the early budget"]
    D -->|"No eligible work"| W["Keep evidence"]
    R --> P["Freeze draft and run preflight"]
    F --> P
    P -->|"Checks pass, A/B off"| C["Check precise rule and protected cases"]
    P -->|"Checks pass, A/B on and due"| B["Independent A/B and native selection"]
    P -->|"Checks fail or strict draft awaits its batch"| Q["Preview with reason"]
    C -->|"Pass and auto-apply"| A["Publish and verify native path and hash"]
    B -->|"Pass and auto-apply"| A
    C -->|"Needs checks or approval"| Q
    B -->|"Needs checks or approval"| Q
    A -->|"Verification fails"| Z["Rollback"]
```

## Validate and evaluate

For two instruction files, see [prompt A/B](plugins/skillcraft/skills/skillcraft/references/prompt-ab-evaluation.md).
For a native skill comparison, follow the [evaluation commands](plugins/skillcraft/skills/skillcraft/references/run-evaluations.md).

```sh
# Validate the Agent Skills format.
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/quick_validate.py" "$SKILLCRAFT" --json

# Development checks from the repository root, with SKILLCRAFT set to the checkout's skill directory.
"$SKILLCRAFT_VENV/bin/python" -B -m unittest discover -s tests -t .
node --test tests/viewer.test.mjs
node --test tests/opencode/*.test.mjs
npm --prefix "$SKILLCRAFT/scripts/opencode-runner" run check
"$SKILLCRAFT/scripts/opencode-runner/node_modules/.bin/tsx" --test tests/opencode/*.test.mts
```

For an offline check of an installed Codex hook, run this test from the
repository root. It copies the plugin into a disposable profile, submits a
synthetic turn through the hook and verifies both messages in the journal.

```sh
"$SKILLCRAFT_VENV/bin/python" -B -m unittest \
  tests.test_learning_capture.LearningCaptureTests.test_installed_hooks_collect_a_turn_without_python_dependencies
```

For Python tests, import `isolated_home` from `tests` and call
`self.enterContext(isolated_home())` before enrollment or launching a client.
A temporary project or a client profile alone still shares the caller's
scheduler and preferences.

The [Reflect context comparison](tests/reflect_context.md) shows how to check
the first decision, immediate full text and a focused second lookup on the
same tasks. It reports skill selection separately from results on new tasks.
The [Reflect recovery comparison](tests/reflect_recovery.md) measures whether
a checked edit helps on unseen tasks after a draft omitted its examples.

For a [native client check](tests/macos_scheduler.md#a-native-turn-between-two-reflect-requests),
start the client and its children with `env -i`, a trusted `PATH` and a private
test directory containing `HOME`, client profiles, XDG directories and a fresh
project. For Codex CLI, run `codex plugin marketplace add /absolute/checkout`
and `codex plugin add skillcraft@pnpwin` in that environment. In `/hooks`,
review and trust the test plugin's hooks. Use the local provider for one synthetic
turn. Match the client's completion event to the assistant message in the
test journal. Stop test processes before cleanup.
For launchd checks use the [dedicated macOS test account](tests/macos_scheduler.md).

After updating the OpenCode runner lockfile, run
`python3 scripts/generate_scheduler_opencode_integrity.py` from the repository
root. The generator downloads the pinned npm archives and verifies their
SHA-512 integrity before writing `scripts/opencode-runner/scheduler-integrity.json`
under the skill. Review and commit the manifest with the lockfile. Scheduler
installation and startup use the packaged manifest offline.

Each experiment needs a new workspace outside the skill, for example
`.agents/skillcraft-workspaces/`. Commands detect Codex, OpenCode, or Hermes
from unambiguous native session signals. Use `--harness codex`,
`--harness opencode`, or `--harness hermes` in a plain terminal, in CI, or when
signals conflict. `--harness chatgpt` explicitly selects the same Codex runner. Each
experiment uses the selected harness for execution, grading and optimization.

For controlled OpenCode evaluations, point `SKILLCRAFT_SERVER` at a separate
server with a clean config and a configured model. The interactive Git plugin
registers SkillCraft in its locations, including locations that would otherwise
be a clean baseline. Codex evaluations start their own isolated App Server.

### File A/B in Hermes on macOS

The Hermes runner uses a private local gateway, a fresh profile for each arm,
and macOS `/usr/bin/sandbox-exec` for file and terminal tools. Use a local Hermes
installation with the native chat JSON stream and terminal-provider APIs. Set
`SKILLCRAFT_HERMES_HOME` to the signed-in Hermes profile if it differs from
`HERMES_HOME` or `~/.hermes`. `SKILLCRAFT_HERMES_BIN` can select another local CLI.

Run from a local terminal with a selected ChatGPT model and deterministic file
checks. Replace `MODEL` with a model available to the Hermes profile.

```sh
fixture="$PWD/tests/fixtures/hermes-file-ab/meeting-actions"
workspace=/path/to/new/hermes-ab-workspace
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/run_quality_eval.py" \
  --harness hermes --model openai-codex:MODEL --skill "$fixture" \
  --evals "$fixture/evals/evals.json" --workspace "$workspace"
"$SKILLCRAFT_VENV/bin/python" "$SKILLCRAFT/scripts/generate_review.py" \
  "$workspace" --static "$workspace/review.html"
```

Each completed run records the observed catalog and a hash of the native
preload in `hermes-proof.json`. Commands can read the fixtures and candidate
snapshot and write inside `outputs/` and the tool scratch directory. The
gateway uses the selected profile's ChatGPT sign-in for model traffic. Check
the proof, artifacts and report before using the quality results.

### Package a skill

Run `compliance.py` on representative native-attachment evidence for each target.
To package SkillCraft, pass the Codex and OpenCode run directories with two
`--run` arguments to `package_skill.py`. Both runs must certify the same hashes.
The packager refreshes both environments before it writes the archive.
Use `--openai-plugin-version VERSION` to also wrap the same skill in an OpenAI
plugin ZIP for Codex.


For opt-in automatic revisions from local sessions and evaluated experience,
see the [learning workflow](plugins/skillcraft/skills/skillcraft/references/learning.md).

## Connection and migration

The OpenCode adapter discovers and authenticates with the local service by default.
For an explicit endpoint, use `SKILLCRAFT_SERVER`; if needed, provide a JSON object
of headers through `SKILLCRAFT_HEADERS` in the process environment. Never commit
credentials. `SKILLCRAFT_TEMP` overrides the temporary execution parent.

For installations migrating from `.opencode/skills/` or the former `skill-creator` ID:

1. Preserve old experiments and hashes as historical evidence.
2. Install under `.agents/skills/skillcraft/` and update active instructions and
   scripts to the new ID. Use `SKILLCRAFT*` variables in place of `SKILL_CREATOR*`.
3. Recreate the Python virtualenv at its new path; activation scripts and executable
   shebangs can contain the old absolute directory. Install Node dependencies too.
4. Move the old copy outside all discovered skill directories. OpenCode can prioritize
   `.opencode/skills/` over `.agents/skills/`. Review the resolved path in both registries.
5. Re-run validation and native execution under the new ID. Old compatibility
   evidence does not certify a renamed or modified artifact.

## Releases

The Codex, OpenCode and Hermes manifests share a version. CI checks each
proposed merge for the next patch or the one-time transition to 0.2.0.
The release workflow publishes the corresponding Git tag and GitHub Release.
See [Release policy](RELEASE.md) for the version command and recovery steps.

## Layout

See [AGENTS.md](AGENTS.md) for development, safety, and merge rules.

```text
.
├── AGENTS.md
├── README.md
├── RELEASE.md
├── .agents/plugins/marketplace.json     # Codex marketplace
├── .github/skillcraft-0.2.0-run         # First release run for 0.2
├── .github/workflows/ci.yml
├── .github/workflows/release.yml
├── scripts/
│   ├── generate_scheduler_opencode_integrity.py
│   └── release.py
├── plugins/skillcraft/
│   ├── .codex-plugin/plugin.json        # Codex manifest
│   ├── .env                              # Minimum Python version
│   ├── hooks/
│   │   ├── hooks.json                   # Codex hook registration
│   │   └── learning_capture.py          # Codex hook entry point
│   ├── package.json                     # OpenCode package and exports
│   ├── opencode.js                      # OpenCode entry point
│   ├── plugin.yaml                      # Hermes manifest
│   ├── __init__.py                      # Hermes register(ctx)
│   ├── src/                             # Plugin-only helper modules
│   │   ├── __init__.py
│   │   ├── codex/
│   │   │   └── learning_capture.py
│   │   ├── hermes/
│   │   │   ├── __init__.py
│   │   │   ├── hermes_history.py
│   │   │   └── hermes_learning.py
│   │   └── opencode/
│   │       └── learning.js
│   └── skills/skillcraft/               # Standalone skill and resources
│       ├── SKILL.md
│       ├── assets/
│       ├── references/                  # Guides and history-import.schema.json
│       └── scripts/                     # Shared Learning, A/B, and run adapters
│           ├── python_runtime.py         # Standalone interpreter check
│           ├── history_sources.py        # Common local history intake
│           ├── history_report.py         # Versioned CLI receipts
│           ├── codex_history.py
│           ├── learning_codex_terminal.py  # Live prompt reconciliation
│           ├── learning_selection_signals.py  # Local selection diagnostics
│           ├── learning_selection_examples.py # Paired session selection examples
│           ├── learning_assessment.py         # Observed results for exact skill versions
│           ├── learning_problems.py           # Version-specific first-pass problems in SQLite
│           ├── learning_problem_report.py     # Repair decisions and unmet requirements in status and review
│           ├── learning_repair_history.py     # Check a published repair on later independent tasks
│           ├── learning_repairs.py            # Bind a confirmed problem to one Reflect delivery
│           ├── learning_controlled.py         # Paired evidence from publication checks
│           ├── learning_followup.py           # Approved windows for later comparisons
│           ├── learning_followup_samples.py   # Prospective task selection and checks
│           ├── learning_followup_holdout.py   # Exclude selected work from training
│           ├── learning_followup_hermes.py    # Verify an approved original profile
│           ├── learning_followup_replay.py    # Isolated runs on a later text task
│           ├── learning_followup_scoring.py   # Blind labels and scoring rules
│           ├── learning_followup_results.py   # Reservations and paired results
│           ├── learning_followup_choice.py    # Report-only selection on complete trials
│           ├── learning_benefit_evidence.py   # Reuse of independent task checks
│           ├── learning_benefit_judge.py      # Optional text-only assessment
│           ├── learning_benefit_store.py      # Local receipts and judge budgets
│           ├── opencode_history.py
│           ├── hermes_session_history.py
│           └── _vendor/                 # Bundled pure Python dependency
└── tests/                                # Regression tests and fixtures
```

Custom OpenCode permissions profiles are recorded as **controlled:false**.
Small evaluation datasets give limited statistical evidence. Human approvals are
recorded separately from automated grades.

## License and provenance

See [LICENSE.txt](plugins/skillcraft/skills/skillcraft/LICENSE.txt) for Apache-2.0. The authoring method incorporates
Anthropic's upstream skill-creator; its original identity, pinned source and
attribution are preserved in [UPSTREAM.md](plugins/skillcraft/skills/skillcraft/UPSTREAM.md).
The bundled PyYAML source includes its [upstream license](plugins/skillcraft/skills/skillcraft/scripts/_vendor/PyYAML-LICENSE).
