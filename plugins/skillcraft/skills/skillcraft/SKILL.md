---
name: skillcraft
description: Create or revise agent skills and reusable prompts, compare versions with A/B tests, diagnose skill selection, and review evaluation evidence for Codex, OpenCode v2, and Hermes Agent. Use when turning a recurring workflow into a skill, improving instructions, or checking a candidate against a baseline.
license: Apache-2.0
compatibility: Learning and evaluations require Python 3.14.0 or newer. Evaluations use a configured model and the corresponding runner APIs. The OpenCode V2 runner also requires Node.js 22+ and shared absolute filesystem paths. Codex uses the App Server. Hermes file A/B requires the local Hermes Chat CLI on macOS and sandbox-exec.
---

# SkillCraft

Start where the user is in the workflow. Identify the intended result, representative
inputs and how to recognize success. Reuse what the conversation or repository
already establishes. Ask only about gaps that affect the result.

| User goal | Start here |
| --- | --- |
| Create a skill, including from this conversation | Follow the authoring decision below and read the relevant sections of the [authoring guide](references/authoring-guide.md). |
| Create a reusable prompt | Follow the prompt workflow below. |
| Evaluate an artifact, check a candidate now, or review a report | Read [evaluation and iteration](references/evaluation-and-iteration.md) for the selected evaluation, then follow the [evaluation commands](references/run-evaluations.md). |
| Improve an existing skill | Follow the authoring decision below. Start from the installed package and check the evidenced problem and protected behavior. |
| Review completed turns for durable corrections or rules | Use Learning in the enrolled project or home, or review selected turns in this chat on request. Start with the skill used in the turn, then check the local catalog before drafting a new one. |
| Import selected local history for Learning | Follow [historical dialogues](references/learning.md#historical-dialogues). Confirm the source profile and selected native IDs, then preview before saving. |
| Enroll automatic Learning or curate local skills | Use the automatic enrollment preset for a new scope, inspect `status` and `curate`, then use explicit pin, unpin, archive, or restore actions as needed. |

## Create

For an explicit request to create or improve a skill, recover the task, inputs,
positive and close negative triggers, deliverable, and a way to check the result.
Inspect existing instructions and files if they can resolve a gap.

- If an unresolved choice determines the deliverable, trigger boundary, or
  validity of the check, ask the focused question in your final reply for this
  turn. Wait for the answer before creating draft files or a candidate. For
  example, when a consumer requires exactly one output format and the owner
  has yet to select it, ask which format the consumer needs.
- Once the consequential details are known, draft in the same turn in the
  requested project or home scope. Use reasonable defaults for details the
  user delegated.

When starting from a conversation, use the relevant turns to identify the recurring
task, durable rules, and confirmed examples. Show which evidence supports each
rule and note where an expected result still needs verification. Keep transient
errors, private details, and credentials out of the skill. For a revision, use the
current package and preserve behavior supported by earlier checks.

For a skill, match the folder and frontmatter name and write a description that
helps the harness select it for realistic requests. Keep workflow and essential
constraints in `SKILL.md`. Put substantial procedures or examples in references
and link them where used. Read the [Agent Skills specification](references/agent-skills-specification.md)
before changing frontmatter and the [script guide](references/script-design.md)
before adding executable resources. Keep licensing and attribution intact.

For a prompt, define the intended output and how to handle incomplete or ambiguous
inputs. Deliver an editable instruction file, representative inputs and a rubric
with observable expectations. Use the user's variable names and record where the
prompt is placed in a model request. For an example-based check, compare the
prompt's requested result with the rubric on at least one normal case and one
relevant edge case. Use the same role, fixture and tool settings when comparing
versions.

For lint, set `SKILLCRAFT` to the absolute directory containing this `SKILL.md`
and `CANDIDATE` to the draft directory. Use the installed SkillCraft virtualenv.

```sh
"${SKILLCRAFT_VENV:-${XDG_DATA_HOME:-$HOME/.local/share}/skillcraft/venv}/bin/python" \
  "$SKILLCRAFT/scripts/quick_validate.py" "$CANDIDATE" --lint
```

If the virtualenv is missing, mark lint as pending and link to the
[dependency setup](references/configuration.md#choose-an-operating-mode).
Save the whole package as a private candidate with `learning.py stage`. Include
the candidate ID, scope, and any pending checks in the result. For “create and
install”, validate and apply that same staged candidate. For an explicit A/B
request, compare the frozen candidate with the clean baseline and the preceding
version when revising. The [session candidate commands](references/learning.md#session-candidates)
cover staging, validation, publication, and rollback.

## Evaluate

Freeze the rubric, model settings, inputs and snapshots before running cases.
Measure skill quality after explicit loading and measure natural selection
separately on positive and close negative requests. Include a clean no-skill
baseline and, for a revision, the previous version. Inspect artifacts, grading
evidence, incomplete pairs and model usage before interpreting scores.

For a one-off check after publication, evaluate the exact published skill
snapshot on fresh tasks outside the training evidence, including when
`ab_before_apply: false`. Use the same tasks to measure outcomes and check
protected behavior against the relevant baselines. Confirm improvement only
when the results show a gain and protected behavior still passes. Report the
measured result. Mark improvement as unverified when evidence is incomplete.

For two versions of an instruction file, use [prompt A/B](references/prompt-ab-evaluation.md).

Choose the harness and profile using the [configuration reference](references/configuration.md).
The scripts detect unambiguous native sessions. Pass `--harness codex`,
`--harness opencode` or `--harness hermes` from a plain terminal. The reference
lists capabilities by harness, including deterministic file checks for Hermes on
macOS. Install runner dependencies for evaluations and open a new workspace for
each experiment. Resolve `scripts/`, `references/` and `assets/` from this
file's directory. See the [workflow diagrams](references/workflows.md) and
[data formats](references/schemas.md) for report and fixture details.

## Improve

Use failed checks and user feedback to identify the reusable correction. Preserve
the preceding version, useful resources and behavior that passed. When selection
is the issue, revise the description and retest triggering and quality separately.
When the output is the issue, revise the instructions or resources. Consider
splitting only when the workflows have distinct requests and deliverables. Check
the new routing on positives and near misses and evaluate the cost of the split.

Show the diff, representative results and remaining limitations. To save a draft,
check it now, apply it, inspect scheduled work, or roll it back, follow
[session candidates](references/learning.md#session-candidates). Run A/B on request
in the manual workflow. A verification request ends with the report. Use the
separate apply action when the user requests publication. Read
[scheduled Learning](references/learning.md#scheduled-learning) before enabling
automatic creation, updates, or session reflection.

[Periodic review](references/learning.md#periodic-review) checks up to ten skills
daily in the automatic preset, weekly with pre-apply A/B. Audit mode reports results.
With `ab_before_apply: true`, Improve mode can revise a description after
repeated missed selections and a held-out gain. Check [Curator](references/continuous-outcomes.md) for rollback
and reversible archival. Consolidation always requires repeated quality and
selection checks on both skills.

With `ab_before_apply: false`, background Reflect reviews completed tasks from
the journal without pre-approved topic train/holdout cases. Consider ordinary corrections
in context, including short follow-ups. Check existing coverage first.
A single concrete result shown in a reply may justify a narrow `SKILL.md`
lesson after independent examination of the work and separate diff review.
Do not infer success from a link, status claim or exit code. For ordinary
reference and script changes require matching verified results on different
inputs from two independent tasks. Keep the existing paths for verified
repairs and persistent owner corrections. Publication requires `reflect`,
`auto_apply` and the applicable `create` or `improve` permission. A later
independent A/B measures benefit. For [automatic comparisons on later tasks](references/continuous-outcomes.md#blind-comparisons),
confirm separate permission and strict A/B. Report measured pairs, unknowns
and costs separately. [Continuous Learning](references/configuration.md#continuous-learning)
queues complex tasks and possible corrections after completion. An idle timer
or the [optional macOS LaunchAgent](references/learning.md#resuming-after-login)
drains eligible work. Check `status` for current permissions, scheduler state,
reuse and measured first-pass results. Install a login job only on owner request.
The due batch takes precedence and ranks
accumulated evidence and staged candidates. Every draft gets checks for format, scope, collisions,
and hashes. With `ab_before_apply: true`
or its legacy fallback, early drafts wait for the due batch
and its approved independent cases and native selection checks. After automatic
publication, the worker verifies the native path and hash and rolls back a
failed check. See the [Learning workflow](references/learning.md#scheduled-learning).
