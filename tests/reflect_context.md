# Measuring how Reflect chooses an existing instruction

[Issue #310](https://github.com/pnpwin/skillcraft/issues/310) follows up on
[#136](https://github.com/pnpwin/skillcraft/issues/136). The measurements below
use [99a07b33](https://github.com/pnpwin/skillcraft/commit/99a07b330e524767a7f191f64593cd3ece1ebe93).
They describe that revision only.

## Repeat the open checks

Run this command from the repository root in the development environment.

```sh
"$SKILLCRAFT_VENV/bin/python" -B -m unittest tests.test_learning_task_target.MissingContextTests
```

The tests use disposable profiles and scripted replies. No provider is required.
The comparison uses identical tasks, evidence and skill bytes in three runs.

1. For the first decision alone, return the ordinary catalog and discard the
   option to retrieve a missing body. No edit may be published.
2. To show the full text immediately, prefer the existing skill on the first
   call. The test checks the exact edit after review and a catalog probe.
3. For the normal path, require the same first prompt and reply as in step 1.
   A valid suggestion naming one eligible target can trigger one fresh decision.
   Check that the result matches the reviewed edit in step 2.

The separate unnamed draft has no new skill or other creation intent. It must
cause no focused request, review or write. The suite also checks refusals,
conflicting evidence, obsolete versions and protected text. An abbreviated
catalog entry alone never proves that an edit is useful.

## Frozen regression cases

The original baseline and candidate used different first prompts after the
schema and catalog changed. The historical comparison still passed on its own
versions. To measure retrieval alone, all three paths ran again on the same
source revision with the original cases, scripted responses and scoring rules.
The first-only and normal paths matched on their first request, response and
starting snapshot. One of 28 cases required enrollment to reject the policy
because both creation and improvement were disabled.

| Path | Expected edits recovered in 27 cases | Incorrect edits prepared | Scripted proposal calls |
| --- | ---: | ---: | ---: |
| First decision only | 4 | 0 | 27 |
| Immediate full text | 12 | 1 | 27 |
| Normal, with a possible focused lookup | 12 | 0 | 42 |

Each run gave the same counts on Python 3.14.10 and 3.15.3. Repeats and Python
versions share cases and do not increase the sample size. No path changed an
unauthorized source.

## Independent synthetic pilot

Codex used `gpt-6.1-terra` at low effort in fresh text-only sessions. Three
completed tasks were presented with each of three skills. One lacked a rule,
one already had it, and one covered a different procedure in the same domain.
Each run had one local skill, with a single catalog term in common with the
tasks. The initial decisions had no bound skill. The first-only path reused
the normal path's first response exactly.

| Path | Model turns | Total tokens | Sum of model times | Checked changes |
| --- | ---: | ---: | ---: | ---: |
| Normal, including the first decisions | 3 | 9,798 | 28.0 s | 0 |
| Immediate full text | 5 | 12,220 | 33.0 s | 0 |
| Diagnostic with the target supplied, missing rule only | 3 | 6,444 | 21.3 s | 1 |

The normal path named the right target for the missing and already covered
rules. Both replies repeated that target in `name` and `matches`. Neither got
a focused request. Replaying only the first decisions with `name` cleared
allowed both lookups. A different name allowed neither. Those six probes ended
before the next answer. [Issue #311](https://github.com/pnpwin/skillcraft/issues/311)
tracks the discrepancy.

Immediate full text led to a proposed change that left part of the rule
ambiguous. Independent review rejected it. Neither automatic path changed the
covered or unrelated skill. These outcomes include an unresolved context and
a disabled creation attempt. Only the full-text path explicitly recognized
the already covered rule. The diagnostic supplied a valid first proposal
with the target and supporting examples. The next decision, evidence check
and edit review used the model. Only this diagnostic changed the disposable
skill. The pilot used a simulated catalog confirmation.

## Performance on new tasks

After freezing the results, each distinct instruction was supplied directly
on the same five unseen tasks. The order rotated by task. Both automatic
paths retained the original bytes and therefore shared that result. Two
separate local checkers agreed on all 15 answers.

| Supplied instruction | Requires the special rule | Ordinary cases | Total tokens | Sum of model times |
| --- | ---: | ---: | ---: | ---: |
| None | 0/3 | 2/2 | 1,576 | 14.6 s |
| Original | 0/3 | 2/2 | 1,930 | 10.2 s |
| Checked diagnostic revision | 2/3 | 2/2 | 2,177 | 11.7 s |

Only the diagnostic revision improved the score, from 2/5 to 4/5. It used
247 more solver tokens than the original across five tasks. The 26 launches
used 34,145 tokens in total, including learning and review. Timings exclude
setup. One task family and one attempt per cell cannot establish general
quality, cost savings or a better default. The pilot did not test natural
skill discovery by a client. The private cases, answer keys and responses are
kept separate from the open regression tests.
