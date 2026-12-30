# Reflect recovery and results on new tasks

[Issue #315](https://github.com/pnpwin/skillcraft/issues/315) separates two questions.
Can Reflect recover a draft with no examples? Does the checked edit help on
another task? Only the second question measures the effect of using the edit.

## Fixed inputs and scripted responses

We ran each set on Python 3.14.10 and 3.15.3 using temporary projects.
The first revision predates [#138](https://github.com/pnpwin/skillcraft/issues/138).
The next two are the accepted change and the phase 4 integration baseline.
The counts below are per interpreter. Both interpreters agreed.

| Revision | Correct installation decisions | Avoidable rejections | False installations | Calls to model doubles |
| --- | ---: | ---: | ---: | ---: |
| `a2bb811e` | 23/26 | 3/4 | 0/22 | 33 |
| `502ed5e3` | 26/26 | 0/4 | 0/22 | 47 |
| `6c3173f3` | 26/26 | 0/4 | 0/22 | 47 |

The ordinary success installed once throughout. The later revisions also
recovered three supported proposals. The extra 14 calls comprised seven
Reflect decisions, four outcome checks and three edit reviews. The catalog
double ran once per installation. A private draft did not count as an installation.

In a separate seven-case check of the first decision, the baseline installed a
revision that repeated a source ID with one example. The later revisions
stopped it before either review. Correct decisions rose from 6/7 to 7/7.
This fresh check is separate from the historical 48-case assessment. Only
aggregate records of that assessment were available for this comparison.

Each revision routed one portable rule in five Home routing cases and one
in three intake cases. Neither set transferred an ineligible rule. Intake
rejected changed evidence. The checks found no protected markers in Home.

## Conditional recovery and ordinary selection

We used the same text-only Codex transport and `gpt-6.1-terra` at low effort.
Each request used the prompt and schema from its source revision.
In the recovery check we supplied the same initial draft with a rule and
an empty examples list to both revisions. The old path stopped. On
`6c3173f3`, a fresh decision cited the correct result. Separate outcome and
edit reviews approved it. A simulated catalog confirmed the temporary update.
With an incorrect calculation the fresh decision skipped the draft.

We also ran the first decision without supplying a draft. The earlier version
proposed an edit that passed both checks. The current version skipped the
task as [unverified](https://github.com/pnpwin/skillcraft/issues/316).
Both requests contained the full calculation. Replaying each response across
all three revisions preserved its downstream decision. One pair of model
responses cannot establish a change in the frequency of skips.

## Independent comparison

Before scoring, we selected the exact revision from the successful recovery.
We tested it against the original skill and no skill. Each session received
one unseen request and its assigned instruction text. The order rotated by
task. Two independent checkers agreed on all 27 scores.

| Instructions | Revised records | Ordinary | Explicit exceptions | Solver tokens |
| --- | ---: | ---: | ---: | ---: |
| None | 5/5 | 2/2 | 2/2 | 3,190 |
| Original | 5/5 | 2/2 | 2/2 | 3,675 |
| Recovered | 5/5 | 1/2 | 2/2 | 3,956 |

The recovered version made one arithmetic error. We selected that task
after scoring and ran two more rotations. All six answers were correct.
These repeats do not change the original scores. The error cannot be
attributed to the edit from this evidence.

The main comparison used 34 turns and 26,441 tokens, including seven
learning and review turns. An identical outcome check reused its response.
The separate repeats used 2,128 tokens. This pilot showed no improvement
or token savings. It tested one task family, direct instruction use and a
controlled missing-example draft. It did not measure natural discovery,
how often examples go missing or the value of the earlier automatic edit.

Run the public recovery checks with
`python3 -m unittest tests.test_learning_deliverables`.
The tests cover successful recovery and refusal after either independent
check fails. The pilot inputs, answers and scoring keys stay separate.
