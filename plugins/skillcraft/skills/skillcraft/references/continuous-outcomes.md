# Published outcomes and library maintenance

Learning uses captured task outcomes to audit published skill versions. The existing
Periodic Review schedule runs the audit and Curator. Use `learning.py status PROJECT`
to see the current counters and `learning.py work PROJECT --periodic-review-now` to request a review.
The periodic JSON report includes version comparisons, signals, and Curator findings.

## Turn capture

Use `learning.py status PROJECT` and inspect `turn_capture` for coverage on
short and long turns. This local calculation requires no model call. It does
not change the evidence required for promotion, review or rollback. The
existing `outcomes` report below retains its historical comparison rules for
older rows. For new rows a verified retry link groups attempts, and a late
correction can invalidate an earlier first-pass success. A journal entry alone
cannot establish a new positive publication result.

| Field | How to read it |
| --- | --- |
| `completed_turns`, `abandoned_turns`, `attempts` | Matched request and answer pairs, explicit cancellations and all terminal attempts including unpaired replies. Prior pairs without an outcome row appear under `legacy_completed_turns`. |
| `tasks`, `current_results`, `first_pass` | An explicit native task ID or verified link can join attempts in one session. Equal prompt text cannot. Later feedback appends a verdict. A failed or corrected attempt prevents a first-pass success. |
| `loaded_turns`, `applications`, `versions` | Loads include missing snapshots. The legacy `applications` count means exact reads per task and version. Use [current_assessment](#current-assessment) to distinguish supported use from a read. |
| `attributed_tasks`, `ambiguous_tasks`, `unknown_outcomes` | A checked joint result stays at task level. A missing version cannot earn credit. An answer, tool exit or lack of complaints alone leaves the result unknown. |
| `instructions` | Grounded Reflect matches stay labeled as inferred. A skill read or an action alone cannot confirm compliance. No supported adapter supplies an independent instruction-confirmation signal. |
| `tool_calls`, `attempts_with_tool_counts`, `tool_errors`, `tool_retries` | Count completed calls where observable, report their coverage and preserve failures. Only an explicit retry link to an earlier call counts as a retry. |
| `duplicate_deliveries`, `delivery_errors`, `late_corrections`, `reasons` | Inspect replays, malformed or conflicting events, unpaired replies, explicit corrections and missing evidence such as `text_only` and `missing_snapshot`. A refusal before admission returns to the adapter without writing a journal row. |

Codex reconciles the hook and transcript by call ID. Desktop recovery alone
can establish text and completion. A matching Stop can add direct reads and
actions without a second wake. When Codex reports cumulative token counts
without a turn ID, SkillCraft requires one non-overlapping turn, matching
increments and a matching count of completed model request IDs. Ambiguous
usage and a completion time unavailable at Stop remain unknown. OpenCode
sums each native token field across distinct completed assistant steps only
when every step reports that field. It resumes its projection from a committed
user message ID and keeps cancellations distinct from replies. A read
that cannot be verified after restart cannot establish an exact version.
On exclusion, OpenCode keeps a one-way digest of the scope and native turn
key in the local journal. It cannot admit the same turn again after losing
the original read metadata. A disputed read can trigger an exclusion but
cannot establish that a skill was applied.

Hermes keeps the profile's journal ID and native attempt ID on a mirror.
The first import binds the journal ID to a digest of its enrolled location.
A copy at a different location returns `duplicate_profile`. This binding
survives receipt deletion so a stale copy cannot restore a removed result.
A separately enrolled profile can use the same session and turn IDs without
sharing message references. For an individual check of the approved source
and version, the mirror keeps digests of the verified input and its task
family. A later permitted sync fills in older mirrors and reconciles aliases
or withdrawn checks. Repeated inputs count once per profile and version,
while all deliveries retain their costs. Matching outputs alone never join
tasks. This adds no check to the project's publication evidence.

The schema stores digests of identifiers, categorical events, references to
local evidence, and available time and token measurements. It adds no copy
of prompts, replies, command lines or tool output. Missing measurements stay
null. These are interactive observations. Background usage is accounted for
separately. Deleting a source message removes its linked attempts. Removing
a linked check or observation removes its verdict. A manual Hermes import
has no shared messages. The next permitted import from the original profile
reconciles removed source attempts and verdicts. If that profile is still
enrolled and the journal has been deleted or replaced, the import retracts
its old mirrored outcomes. A subsequent automatic sync links retained receipts
to the corresponding shared messages. No process watches other profiles for
deletions.

The first eligible open rehearses the additive migration on a private,
temporary SQLite backup of a populated journal. It checks row counts and
database integrity before updating the original in a transaction. The backup
expires with that migration. An error aborts the upgrade. Earlier releases
can still read the original tables. To pause new outcome records, disable
reuse tracking or session capture. With session capture still authorized,
a pause in reuse tracking keeps delivery IDs and exclusion checks active.
A permitted Hermes import can still retract expired receipts. It adds no
new outcome records until tracking resumes.

## Selection diagnostics

Inspect `turn_capture.selection` in the same journal as the work. For Hermes,
use the original profile. Imports, mirrored copies and text-only recovery do
not add opportunities. This read-only report needs session capture and local
reuse tracking. It makes no model calls and cannot start a comparison, revise
a skill or affect first-pass credit.

`observed_turns` counts direct, completed turns with inventory evidence,
excluding unknown clients and turns marked as explicit or uncertain.
`descriptions` counts enrolled entries on those turns. Codex CLI and Desktop
can report `shown` or `hidden` when the current root turn contains the native
developer catalog, the name and path match uniquely, and the snapshot stays
unchanged. A catalog entry without description text is hidden. Missing,
ambiguous and earlier catalogs leave visibility `unknown`. OpenCode and
Hermes inventory and load events cannot by themselves verify exposure
of a particular description in the model input.

Each row in `signals` identifies the client, skill, observed read version,
visibility on the original opportunity, basis and count. The version belongs
to the confirmed read. An unread turn alone cannot identify a version.

| Basis | Observation |
|---|---|
| `correction_added_read` | A linked correction introduced one verified read and the corrected answer received confirmation. |
| `correction_dropped_read` | A confirmed correction followed a read without another observed read of the skill. |
| `repeat_without_read` | After a confirmed result with one skill, the same complete request appeared again without a read. Confirmation of the new result clears this signal. |

`possible_misses` counts the first and third patterns. `possible_false_triggers`
counts the second. Both include unknown visibility, which remains explicit in
the rows. Inspect `visibility_gaps` separately. A hidden description suggests
checking client settings before editing it. The model may reuse context
without reading a skill again, or the correction may fix an unrelated error.
Only a separate, approved evaluation can test a change in natural selection.

The report uses live tasks in one client, scope and profile. Older records
without a profile marker can match only within one session. Exact repeats
keep their task identities. Counts are observations, not independent samples.
Detected explicit selection, unidentified clients, child or incomplete Codex
turns, ambiguous reads, conflicting versions, incomplete or redacted requests
and corrections without confirmation cannot qualify. A correction with missing
profile evidence can invalidate a previous lead but cannot establish a new one.
Removing a source or revising its verdict changes the next report. No request
text, paths or profile identifiers appear in the report.

## Request timing

Run `learning.py status PROJECT` and inspect `request_timing`. The report
covers this journal. It requires the same opt-in as turn capture. A missing
report on an empty scope, `disabled`, or a count of zero does not establish
zero cost. Existing journals have no measurements for prior requests.
A journal with a known timing version can restore missing tables and
cleanup triggers after rehearsing the change on a temporary backup.
It expires measurements whose sources are gone. If the link table is lost,
background measurements lose their evidence and expire too.
`unsupported_schema` pauses measurements on unknown or incompatible layouts.
A compatible turn journal remains usable.

- `foreground` counts direct, paired observations of a live request and
  its terminal event, including available errors and cancellations. A
  recovered transcript alone, replay or history import cannot start the
  clock. A Hermes mirror preserves the original sample and timestamps.
  `pending_foreground` counts unmatched admissions on the current system
  boot and stays null when that boot cannot be identified. After a missed
  Stop, the source timer can clear a verified Codex terminal without adding
  a timing sample. Unverified starts can remain pending. This count cannot
  tell whether the user is still waiting.
- `background` counts runner launches in eligible automation jobs, including
  procedure comparison and periodic review. `sent` counts local dispatch
  attempts at the client API, including calls rejected by the client or
  server. `admitted` requires a returned turn or prompt identifier.
  `admission_unknown` counts dispatches without that confirmation.
  `dispatch_unknown` counts launches for which even the dispatch is uncertain.
  For example, a missing Hermes receipt alone cannot establish that the gateway
  rejected the connection. None of these counts proves provider execution.
  A failed preflight can produce
  a launch without a dispatch, even if a session has already been created.
  An automatic client can also wait between launch and dispatch while a
  user turn is active. This wait is outside the native request interval.
  See [interactive priority](learning.md#interactive-use-of-a-shared-provider)
  for the live worker status. `runner_retries` counts additional launches by
  the existing retry loop.
  An interrupted worker can lose samples before the job has flushed its
  results. Use the existing attempt ledger for budget decisions.
- `groups` separates client, operation, provider resource and model. Local
  aliases such as `resource_1` identify matching provider labels within
  one report. A label does not prove common hardware, credentials or quota.
  Ambiguous or unavailable routes remain null. Aliases may change when
  evidence expires. Do not join aliases across journals or status calls.

| Client | Live turn | Background runner |
| --- | --- | --- |
| Codex CLI and local Codex in ChatGPT Desktop | Matching transcript event times on the wall clock. A Stop hook can precede the terminal record. A final message cannot establish the first text delta. Unidentified originators appear as `codex`. | Monotonic App Server dispatch, nonempty answer deltas and matching terminal notifications. |
| OpenCode V2 | Native wall times and, when available, monotonic subscriber times. Text times require a complete sequence of start, delta and end events with matching lengths. Stream delivery also checks the projected text. | Monotonic dispatch and observed completion. Polling stored parts cannot time the text stream. |
| Hermes | Monotonic turn hooks. A first API chunk may contain no text. Supersession alone cannot establish an end time. | Local chat invocation through return or interruption with a request receipt. A connection failure before the session does not count as a dispatch. Buffered output has no reliable fragment times. |

`metrics` reports milliseconds unless the field names another unit. Each
distribution includes the number of known and missing observations, the
median and the nearest-rank 95th percentile. Check the sample count before
interpreting the tail. `first_text_latency_ms` measures start to first
nonempty text. `duration_ms` uses the terminal boundary. For completed
answers, `output_tokens_per_second` divides reported output tokens by the
positive span from first through last text. It can include non-text tokens.
A single timestamp cannot establish this rate. `queue_wait_ms` starts at
the original early queue entry or the scheduled item and ends at each
dispatch. `dispatch_wait_ms` starts at runner launch. Missing queue times
and queue times from a different boot remain unknown. `usage`, `retries`
and `throttled` count only reported values. A sum with missing observations
is partial. Unknown fields never contribute an invented zero.

Three views compare foreground and background intervals in the same journal
and system boot. Confirmed preflight failures count as launches and cannot
form a request pair. Unconfirmed dispatches contribute unknown pairs.
Touching endpoints contribute no overlap. A wall clock alone
cannot establish cross-process order.

- `native_overlap` uses directly comparable monotonic request boundaries.
  Live Hermes hooks expose them. Codex transcript events and OpenCode
  projections on the wall clock do not.
- `capture_overlap` uses the local interval between the two foreground
  journal writes. It can include hook and projection delays.
- `delivery_overlap` compares supported live events with background runner
  events. For Codex CLI (including `codex exec`) and local Desktop, a new
  tracked prompt and its matching Stop each read wall time between two
  local monotonic readings. The pending turn keeps those numbers, the
  client category and a provider digest. Stop, session restart or the next
  accepted prompt clears this reference. If the client exits without Stop
  or a write fails, it can remain in the private session state until then.
  The pair must agree within clock rounding on the same boot, client and
  provider. Both events must fall within one hook timeout (10 seconds)
  of their receipts. Inconsistent readings, a stale event, replay, missing anchor
  or uncertain client leaves the interval unavailable.

  Codex measures from the local prompt receipt to task completion. It
  never projects task start back beyond the first clock reading. If Stop
  arrives first, a timestamped final answer item can establish delivery.
  Its time leaves native completion unknown. The scheduler compares those
  two kinds of intervals separately. Neither journal write supplies a
  missing event time. The comparison assumes the clocks advance together
  between observations. A jump that reverses between readings can go unseen.

  The OpenCode V2 subscriber timestamps each event before
  ordered processing. It discards timing across recovery, a change of
  connection or a full event buffer. The process-relative Bun clock uses
  the interval bracketing the original user insert to bound its offset from
  Python. The bounds include millisecond rounding. A repeated insert cannot
  supply a new anchor. The comparison assumes the clocks advance together
  over this turn. A detected local clock jump discards the alignment.
  If an offset could change the overlap decision, the pair
  counts as unknown. Even when overlap is certain its exact duration can
  be unknown.

For example, the OpenCode subscriber can receive text, the background Codex
runner can receive a nonempty delta, then OpenCode can receive more text.
`streams_when_overlapping` counts an interleaving only when that order or
its reverse holds across the whole clock uncertainty interval. Disjoint
complete streams count as separate. Coincident or missing events can leave
the order unknown. Polling, buffered output and a final answer alone cannot
confirm a switch. None of these observations establishes simultaneous
provider execution or a change in latency caused by Learning.

The timing tables hold numeric samples, categories, boot and route digests,
and local links to existing evidence. They retain no message text or raw
provider URL. Removing the turn attempt removes its sample. Removing a
recorded job or one of its linked inputs removes the associated measurements.
Periodic review tracks evidence per selected skill, including forced runs.
An expired input prevents saving new measurements for that item.

After a background call, the worker rechecks enrollment before reading the
job and its dependencies, between writes and before committing the samples.
For a routed Home lesson this includes the originating project and any
participating Hermes profile, even when a later worker handles the queue.
The worker repeats these checks during database lock waits. If approval changes,
cannot be read or the write times out, the worker rolls back the unfinished
group of samples and links. Earlier completed groups keep their own links.
The worker commits a batch item or marks a periodic review handled first.
It checks approval again before writing measurements in a separate
transaction. Callers with an unrelated open transaction skip
the measurement. The completed result, attempt accounting and schedule
remain independent of these optional measurements. A missing measurement
never triggers a second model call.

Generating the report adds no model calls. The scheduler checks pending
live prompts to [defer competing work](learning.md#interactive-use-of-a-shared-provider).
Measurements never grant comparison or publication permissions.

## Instruction attribution

When the exact loaded version is available, Reflect can return an instruction
quote and a matching excerpt of the outcome in the same model response. A
multi-step procedure can be quoted in full from the complete catalog entry
when the outcome supports every step. The outcome excerpt is limited to 350
characters. The lesson records only hashes of matching excerpts in
`inferred_instruction_use`, with the source ID, skill and version. This is a model inference. It cannot
certify a result, qualify a publication or turn a load into a measured success.

## Current assessment

Read `current_assessment` in `learning.py status PROJECT` next to
`publications`. The latter retains the original lesson and its publication
checks. Match its `source_id`, name and `candidate_hash` to a version row.
The new report describes retained observations as of `as_of` in UTC.
Reading status recomputes the view locally from retained rows and never
runs a model. Compare `data_version` to identify a changed estimate.
`as_of` is the report time and can change on an identical reading.
Numbered model labels apply only within a report. A version's `data_version`
tracks the model used for each attempt even if its display label stays the
same. Renumbering caused by unrelated timing records does not change it.
Missing history stays missing.

Each row separates scope, profile, source, skill name, snapshot hash and
client. Within a row, repeated verified inputs count once in the rates,
outcome counts and comparisons. An approved artifact check identifies the
case and input. Otherwise, a verified task check links the literal and
normalized inputs within a family. Similar wording alone never merges tasks.
Without that identity, including on legacy Hermes mirrors, distinct native
tasks stay separate. Their count can exceed the number of independent inputs.
Disagreements withhold credit. A later checked correction can establish a
repair without restoring first-pass success. Resources still include every
attempt, and recent decisions retain the individual task records. A task
spanning distinct checked inputs counts as one ambiguous load. Its joint
result supplies no additional measurement or matched comparison.

The same task can load multiple skills. Its joint result alone
cannot establish which instruction contributed. Duplicate deliveries,
repeated reads, attempts at a correction and a reimported mirror do not
create additional tasks. Conflicting checks of the same joint delivery
withhold individual credit and retain the evidence IDs for inspection.
The newest 20 decisions per row include the
method, evidence IDs, data revision, conflicts and any observed problem.

| Field | Interpretation |
| --- | --- |
| `loaded_tasks` | Unique completed tasks with an exact read of this version, counting each verified input once. |
| `observed_outcomes` | Outcomes supported by local checks or explicit feedback before model inference. See `observed_outcome` for each recent task. A shared delivery alone gives no individual verdict. |
| `task_outcomes` | Known success, corrected answer, failure or unknown across loaded tasks. An artifact check, a verified native check, linked feedback or a validated independent assessment can support a result. A successful command alone cannot. |
| `applied_tasks` | Tasks with a grounded instruction match in an independently reviewed delivery. A review of a patch cannot establish application. |
| `measured_tasks` | Tasks with a known outcome and confirmed use on that delivery (`result_applied`). An earlier application cannot certify a later repair. |
| `coverage`, `first_pass_rate`, `correction_rate` | Measured / applied, first-pass successes / measured, and corrected / measured. Each ratio includes both counts and a descriptive 95% Wilson interval. A zero denominator gives a null rate and interval. Related tasks can be correlated. |
| `instruction_effects`, `effect_sources`, `judge_share` | Counts of helped, harmed, neutral and unknown, their origins and the share of loaded tasks with judge conclusions. These inferences cannot authorize a change, rollback or archive. |
| `resources`, `models` | Known sums, coverage and complete totals across attempts. Tokens require both input and output. Unknown totals stay null. Model identities are opaque. Costs of joint attempts can appear in more than one row and cannot be summed across skills. |
| `follow_up` | Advice for this version and client. Reading the report cannot schedule a change. |

An unambiguous observed failure or correction without conflicting evidence
gives `improve`. The existing worker still checks the approved scope and
training evidence. A judge's suggestion alone cannot trigger a revision.
If there is no contrary evidence, a successful observed task with supported
application and a positive effect estimate gives `keep`. Use `monitor` for
inconclusive results, including conflicts. A version without observed loads
has no task row.

For example, ten supported applications with six measured outcomes and
four first-pass successes give coverage 6/10 and a first-pass rate of 4/6.
A later explicitly linked correction invalidates the first success. A
completed repair needs its own support. Earlier evidence stays in the journal.
Each exact snapshot starts a separate series.

The worker can reuse an independent Reflect check only when its source
version, lesson, request and delivered result still match. The
[optional judge](configuration.md#optional-benefit-judge) can inspect
remaining gaps. It must quote the requirement, answer and any claimed
instruction, provide an independent check and consider an alternative.
The judge records a specific step visible in the answer or actions even if
the step failed or the request also required it. That match alone cannot
establish that the skill helped. The effect can remain unknown.
The prompt hides the optimizer's forecast. Invalid references and
unattributable statements cannot supply a positive conclusion. The local
receipt stores categories and hashes. The profile shares only a validated
receipt on the next Hermes import. Unchanged inputs and judge profile
reuse the decision, including an abstention.

The importer checks the read version, event history and cited actions in
both journals before retaining a judgment. A paused import can retract a
stored judgment whose evidence expired. It cannot add or replace one.

New judge entries in `recent[].independent_checks` include the quoted
step's digest in `instruction_id`, cited event IDs and a `diagnosis`.
The judge explains its check in the response. The local judgment stores
only the following categories and evidence references. The OpenCode server
can also retain the [judge session](configuration.md#optional-benefit-judge),
including the prompt and response, under its own history policy.

| Category | Interpretation |
| --- | --- |
| `possible_error` | A mistake possibly `caused` by a harmful step on a failed task, or `prevented` by a helpful step on a successful one. These are hypotheses. |
| `avoidable_work` | An `unnecessary_action` requires a cited action event. The judge can also flag `redundant_output`. |
| `improvement` | A suggestion for the identified step to `clarify_scope`, `correct_step`, `add_check` or `remove_repetition`. |

Each category also allows `none` or `unknown`. Older receipts lack the
diagnosis and remain usable without a second call. A suggestion supplies
neither an editable instruction nor permission to roll back.

If Reflect later verifies a delivery the judge already assessed, the
report keeps both conclusions in `recent[].independent_checks`. Each
entry identifies the method, evidence ID, use of the instruction, outcome
and estimated effect. Agreement counts once. Opposing independent
outcomes flag a conflict and leave the outcome and effect unknown.
A directly observed failure still counts as a failure. A judge that
disputes a verified success cannot turn it into an observed failure.
The combined outcome stays unknown and the observed result stays visible.

`comparisons` uses only shared task families of a published revision and
its recorded source, within one profile and client. The `candidate_id`
identifies the last confirmed publication of that content. For example,
after A → B → C → B, compare the second B with C and C with the first B.
The aggregate `versions` history still contains both occurrences of B.
Use publication receipts for ordering. A candidate's staging time and
the order in which sessions arrived do not establish publication order.

Separate the two periods before counting repeated inputs. For successive
revisions every attempt needs a start and finish within the same period.
Exclude tasks that mix versions or overlap the interval from the promotion
intent to confirmation of the installed snapshot. A single legacy revision without a
publication receipt can still identify a unique pair of snapshots.
`comparison_gaps` records `unconfirmed_lineage` for conflicting, reverted
or incomplete publication history and `unbound_period` when one side has
no tasks that can be placed in its period. In either case no delta is
reported for that pair.
After a dated rollback or an older receipt without a confirmation time,
two subsequent confirmed publications can establish a fresh pair.

Inspect sample sizes,
model mix and missing observations on each side before interpreting
resource changes per loaded task. This estimate never requests a control
run. Its `controlled_delta` stays null even for a positive observation.
Only a [matched follow-up](#blind-comparisons) can change the top-level
`controlled_comparison` from `not_measured` to `measured`.

### Publication comparisons

`current_assessment.publication_comparisons` reports existing verification
pairs separately, even before the first later use. Match the candidate ID,
source and snapshot hashes. SkillCraft checks the local publication record
and the saved benchmark digest. It omits missing, incomplete or incompatible
comparisons. A change to the live assessment never rewrites the publication
record or launches another comparison.

For each baseline (`without_skill` and, for a revision, `previous_skill`),
`pairs` counts matched cases and repeats. For `pass_rate` and `tokens`,
`delta` is the mean of the published version minus the baseline on the same
runs. A negative token delta means fewer executor tokens during verification.
It excludes optimizer and grading costs. Missing measurements leave the
delta null. These reports do not store executor tool counts, so the
`tool_calls` values are null.

`dataset_scope: verification_cases` does not identify a data split.
`mixed_training_holdout` combines training and withheld cases in periodic
verification. Neither result establishes a gain on later tasks.

### Follow-up window

With [separate permission](configuration.md#follow-up-comparisons),
`current_assessment.followup_comparisons` shows the limits and the number
of publications observed by the last eligible scheduled pass. The pass
checks the selected source, native catalog confirmation, active version
and existing snapshots. For a revision both versions must match. A new
skill has no predecessor. Missing approval, unresolved links and unverified
publications do not open a window. A profile-local Hermes approval alone
cannot open one in the shared project.

The journal stores fingerprints, the observation time and the last message
sequence, including pending requests. Repeating the pass preserves the
boundary for an unchanged publication. A replacement starts another window.
The status command never starts a window. An `observed` status describes
the previous pass and cannot authorize a launch or establish any benefit.

Only the first complete exchange of a new live root session can qualify.
Both its native start and its user message must follow the boundary.
Learning needs an exact read-time snapshot of the published version.
A version inferred at the end of a turn is insufficient. The first
supported tasks are transformations of text supplied in the request,
such as sorting a list. A missing input, attachment, prior conversation,
additional tool action or overlap with a known case prevents selection.
Such work still contributes ordinary observations where eligible.

Before spending comparison budget, the worker checks earlier completed
requests in the journal even if they preceded publication or the current
permission. A turn available to ordinary Reflect can already have influenced
the skill. A complete request is still a repeat if the answer changed or
only a nonempty answer preview remains. The worker checks these inputs
even without an optimizer receipt. Both messages must have reached the journal
before reservation. This includes earlier work recovered while the current
answer was pending. A truncated request preview cannot identify a shorter
request. Learning uses the retained full text when available. The worker
repeats the check before dispatch. Capture still reserves provisional
tasks without doing this history review.

The worker also checks earlier selections and completed trials for the
publication, including trials that finished while this answer was pending.
It compares the transformation and the supplied data. Adding “Please”
or asking for the answer to the same
quoted sorting task does not earn another trial. The worker recognizes
common introductions and acknowledgements outside a quoted translation
input. For simple sorting requests such as “Sort numbers” it also recognizes
a closing after a list and equivalent separators between numbers. It
recognizes common English and Russian format declarations such as “using a
decimal comma” and “с десятичной запятой”. In that format, `7,5; 1,2` has
two numbers and `7;5;1;2` has four. The same list can have spaces after
semicolons or end with a separator followed by a closing such as “Thanks!”.
This applies to simple numeric sorting instructions with an explicit
format. They can include a list, grouping or rounding qualifier. With more
complex wording or multiple commas in one item, the worker uses the usual
list separators. It keeps sort direction and
retains the supplied text for literal tasks such as counting characters
or sorting phrases. For example, “no” and “no thanks”
are different phrases. For a direct request to extract JSON values
or a named top-level field, the worker compares decoded strings and keeps
field boundaries. For example, in `Extract field "urn:key" from JSON :`
the first colon belongs to the field name. If that field exists, writing
its name as `"urn\u003akey"` in the same request selects it again. Neither
this spelling change nor spacing between instruction words adds a trial.
If an older series already includes both spellings, the report keeps the
comparisons and their costs and abstains. Requests for byte positions
or original escape sequences keep the source text, as does a request for
JSON output alone. Different inputs can have the same answer.

Two requests can have the same words and digits after normalization.
Learning checks their original inputs before treating them as separate
trials. With the same instruction, sorting `-42, 16, 8` differs from
sorting `42, 16, 8`. Sorting `+42; 16; 8` repeats the second task.
The worker also distinguishes simple numeric expressions such as
`8 + 5` and `8 - 5`, comparisons such as `> 5` and `< 5`, and explicit
case-sensitive targets. For example, `k` and `K` select different fields
if both exist in the same JSON document. For a literal task, case, spaces and punctuation
can be data. For example, counting question marks
in `Are you coming?` differs from counting them in `Are you coming.`
The worker checks earlier matches, including retained tasks from an
older publication. It checks matching words against the recorded turn
again before reporting a winner. A missing, incomplete or inconsistent original, or a
difference the worker cannot confirm, keeps the exclusion in place.
These checks cannot establish independence for arbitrary paraphrases.

The shared journal records references and fingerprints. It does not keep a
second copy of the dialogue. For Hermes the original text stays in the
approved profile. Learning rechecks that profile, the automatic import
approval and the matching mirror. For an earlier Hermes import it checks
the original input in the approved profile even when the words differ.
This includes manual imports without a shared message sequence. Without
current approval to check a required profile, the task cannot qualify.
If a manual or automatic Hermes import adds feedback or observations
between a request and reservation of its answer, Learning skips that
comparison. It keeps only the latest import time and message sequence
for this check. Existing selections keep their original boundary.
Check the selection counts before interpreting results.

- `reserved` counts provisional tasks withheld from training on capture.
- `ready` counts tasks rechecked by the scheduler. One task can wait per
  publication, client and profile. Other independent tasks remain available
  for learning. Readiness alone says nothing about the skill's effect.
- `exclusions` groups reasons such as an unconfirmed version, overlap,
  unavailable inputs or an existing selection.

The selected session, retries, recognized copies and quoted exchanges
remain separate from optimizer inputs, including later history imports.
Learning uses the same request comparison described above to recognize
copies in complete messages and quoted requests in later history. It keeps
multiline input together when a message is a block quote or uses explicit
speaker labels such as `User:` and `Assistant:`. It does not interpret words
inside a literal input as instructions to split the message.
It checks before planning and again before dispatch. For example, changing
“Please sort” to “Kindly sort” and giving a different answer does not
release a copy for training. Other tasks in the same batch can still
train. These exclusions continue after comparison permission ends.

Checks include complete redacted messages when already retained. When
importing feedback from Hermes, Learning checks the corresponding session
in the profile. For a match, it links the profile and session identifiers
to the selected attempt in the project journal. The link expires with the
attempt. A repeated import can restore a missing link. Matching native
session IDs remain separate when the turn identifies a unique profile.
An approved Hermes import also stores a fingerprint of the compared request
with the retained attempt. This lets Learning recognize a copy even if
the profile is later unavailable. Releasing a provisional task for training
or deleting its attempt removes that fingerprint. For older mirrors,
Learning can use a matching original during a local pass or import.
An approved repeat import can restore or refresh the fingerprint. An old
fingerprint alone can recognize the original spelling of a JSON field but
cannot establish every equivalent spelling without the original. If neither source
is available, the old prompt fingerprint can still match a change of a
single supported introduction with the same normalized task. This older
fingerprint cannot prove a difference in case, punctuation or spacing.
Learning keeps that ambiguous match out of training. With a verified
original or a new request fingerprint, the additional comparison preserves
those distinctions for literal inputs. Existing whole-prompt exclusions still apply.
These checks do not establish equivalence for arbitrary rewrites.
The original observations and linked feedback remain available for
assessment. Renewing permission cannot reuse old selections.

### Blind comparisons

With [permission and budget](configuration.md#follow-up-comparisons), the
scheduled worker can use a ready task once. It checks the original evidence,
versions and permissions again at admission and before saving the grades.
An unavailable source, a protected example or a request that explicitly
names the skill can prevent a comparison. Check `exclusions` and `states`.
The original work remains available for observational assessment.

Each solver gets the same request in a fresh text-only session. One gets
no skill, one gets the published instructions, and one gets the previous
instructions for a revision. The model, limits and scoring rules stay fixed.
The worker shuffles the runs. It gives a fresh grader the request and
independently shuffled submissions under letter labels. It withholds the
label key, the skill texts and the original response. A recognized copy of
an instruction in a submission stops the comparison before grading. The
check covers whole bodies, multiword lines and sentences. Short fragments
and paraphrases can escape detection. Tools and real actions are disabled.
OpenCode requires a catalog free of file-backed skills. The OpenCode server
can retain its archived sessions under its own history policy.
This tests the instructions when supplied. It cannot measure discovery.

For Hermes, all solver arms must report the same responding model.
The grader can use another model. A switch between solver arms stops
the trial with `environment_changed`. If a call reports several different
models or any reply lacks a model ID, the trial stops with
`unconfirmed_environment`. Calls already made still count. Repeated
replies naming the same model are compatible. A switch in either role
between tasks starts a separate group, even on the same requested route.
The journal stores a protocol fingerprint without the responding IDs.

Read `current_assessment.followup_comparisons` in `status`.

- `comparisons` groups results by publication, versions, client, profile
  and protocol, including the solver and grader environments. Each group
  records usage separately for every arm and the grader, including failures.
- `matched_tasks` counts tasks with at least one known pair. Within each
  group, compare the published answer against each baseline separately.
  The pair reports wins, losses, ties, unknowns and the pass-rate difference.
  Wilson 95% intervals apply to each pass rate. A match proves that a
  comparison ran. Even a win on one task leaves considerable uncertainty.
- `resource_delta` subtracts the baseline from the published result on
  the same known pairs. A negative value means less usage. Missing token,
  cost or elapsed-time data leave the corresponding total unknown.
  Include grading and failed work when estimating overall costs.
- Missing evidence, a failed run or a grader that cannot decide gives
  no win. Conflicting grades on identical text become unknown. The worker
  keeps no replay transcript in the journal and makes no publication
  or rollback decision from these grades.

`calls_24h` and `input_bytes_24h` include active reservations. A group
deferred before any admission can wait for a later pass. After an uncertain
interruption the reservation counts in full and the worker cannot retry
that task. Renewing permission leaves the rolling charge in place.

### Choosing an outcome

Read `decisions` alongside `comparisons`. Each decision identifies an exact
publication with trials. Its `choice` is `published`, `previous_skill` (for a
revision), `without_skill` or `abstain`. Check the `reason` and the individual
`groups`. A group's `leader` describes its recorded grades, even if a later
publication has superseded that trial. Only the top-level `choice` applies
to the current publication. The selection concerns forced use on eligible
tasks only.
`discovery` stays `not_measured` and `action` stays `none`. This report cannot
publish, remove, retry or roll back a skill.

`complete_tasks` counts tasks with known grades for **every** variant.
Two wins against different controls on different incomplete tasks count as
zero complete tasks. An incomplete or interrupted trial prevents selection.
The report rechecks the inputs of stored trials, including earlier results.
If a request or session repeats, or the original inputs cannot establish
independence, the decision is `abstain` with `dependent_inputs`. The report
keeps the recorded pairs, complete trial counts and costs. It reports no
group leader or probability bound for that decision. Checking a Hermes
request requires the original profile and its current approval. No trial
is repeated to fill a gap.

Earlier Hermes fingerprints cannot prove which models answered. The
recorded grades, pairs and costs remain visible. A complete group with
such a fingerprint has no leader or error bound and prevents a choice
for that publication (`unconfirmed_response_models`). New trials cannot
lend it support. A new publication has its own window.

The report also abstains on a stale publication or lost history.
An expired trial loses its publication link, so its loss
affects all sampling windows open in that journal at the time of the trial.
Observed corrections or failures on the published version in its window
veto a recommendation to keep it. A late Hermes import needs evidence
that the original attempt or session started in that window. Import order
alone cannot date a correction.

Each client, profile and protocol must independently support the same
choice. A variant must pass whenever any competitor passes. Let `w`
(`weakest_wins`) be its fewest wins against any one competitor, and `k`
the number of variants. The report requires `k × (k − 1) × 2⁻ʷ ≤ 0.05`.
For example, six straight wins over both controls give a bound of 0.09375.
Seven give 0.046875. Ties add no wins. A loss rules out that variant for
the series, including at later reads.

The bound assumes independent tasks and conditionally even odds of either
direction on each discordant result under equal performance. The probability
of reaching `w` wins before the first loss is then at most `2⁻ʷ`, even with
repeated looks. The multiplier covers all directed pairs within a series.
Selection bias, correlated tasks and systematic grader errors can violate
these assumptions. The result cannot establish an effect on other work.

Equal pass grades cannot establish equal quality or equal correction rates.
Trial costs do not cover the full costs of learning and later corrections
for each alternative. The report leaves `net_savings` unknown and never
breaks a quality tie by price alone.

## First-pass success

The older `outcomes` view used by existing maintenance checks keeps its
original calculation.

A skill load is counted when the native capture records the exact skill snapshot hash
on a completed turn with a matching user request. A measured outcome additionally
requires a version-bound deterministic artifact check, a verified native task receipt,
or explicit user feedback linked to that turn. A later captured correction or failure
overrides a positive verdict. A task whose receipt records corrective work also fails
the first-pass measure. An ambiguous skill binding can count as a load for each
observed skill and has no attributed outcome.

The first-pass rate divides successful measured repeat tasks by all measured repeat
tasks. A task family comes from an approved case, the verifier's task class, or the
same normalized request key. Checked replays of the same input within one version
count once. For feedback-only tasks with the same normalized request, a session
contributes one result to a version. The report includes the numerator, denominator,
and count of loads with missing outcome evidence. Unknown outcomes are excluded from
the rate. An empty denominator has a null rate. Captured observations cover only
the visible tasks and known feedback. The rates describe the checked sample and cannot
establish the causal effect of the skill or how often the skill is used outside capture.

## Review and rollback

Periodic Review compares the deployed snapshot with its saved predecessor.
For each task family it matches the same scope, enrolled source, profile
and known client on both versions. CLI and Desktop remain separate. A
follow-up reply without another read leaves the original attribution intact.
Older turns without a matching source receipt cannot establish a regression.

For Hermes, the project can prioritize an independently checked failure
received through automatic sync. Both message references must belong to
the same enrolled profile. The check must match the source, version and
input. A linked correction can invalidate a pass. A read alone counts as
unmeasured. Multiple distinct checked inputs on one turn cannot assign
a regression to any one of their families. An independent failure still
raises a signal. An older copy without an automatic sync record needs another
permitted automatic sync before it can establish a checked failure.
Manual imports may retract expired evidence. They cannot give a new check
priority, even if the turn was synced automatically in the past.
This signal supplies no training text, permission to run A/B or decision
to publish or roll back.

Starting with the first dated revision, periodic review uses the same
time boundaries as the current assessment. Known task times must be
strictly before the exchange intent or strictly after confirmation on
the corresponding version. For a single revision, missing times do not
invalidate other evidence. Standalone comparison results and feedback
without a journaled attempt remain available. An automatic Hermes import
links a correction and its reproduced example to the specific profile's
attempt. Exact copies retain one feedback record. An automatic replay can
link that record to a second eligible attempt without changing its original
owner or granting another repair attempt. A reserved copy keeps both
forms of the feedback out of ordinary training. For a copy imported before those
links were recorded, the next permitted automatic sync can establish the
additional link. A checked input seen before or during a repair cannot
certify a fresh use of that repair.

When the same content returns, periodic priority uses the latest publication
and its immediate predecessor. After A → B → C → B, only the last B and C
contribute to this comparison. Match feedback to the original use, even if
it arrives later. A previous use of B cannot reopen the review or supply
an example for the new B. Tasks without a clear period stay in the full
history. Recheck saved examples before sending them for improvement.
When a saved comparison resumes after the same content was republished,
skip the obsolete plan. The next review can select the new publication.

Each shared combination contributes one first-pass rate per version, with
equal weight across combinations. This keeps changes in the client or task
mix from looking like a change in success rate. `matched_families` counts
these combinations and `matched_measured_tasks` retains their sample sizes.
Repeated problems must occur in the same previously passing combination.
A directly checked failure for the enrolled snapshot can independently
prioritize a review even with an unknown client or no predecessor.
For repeated inputs, join both literal and normalized checks within the
same group. If the first answer lacks a check, one unambiguous checked
input from linked retries can identify a replay. The first correction
still counts. Each attempt keeps its own evidence and resource use.
A failure from a task spanning versions retains its own
direct signal without lending a verdict to a comparable copy.
Existing separately configured audits run according
to their approved policy. Managed reviews otherwise use the local evidence report
and can pass eligible corrections to the Reflect queue. A/B stages use the existing
consent and runner checks against approved train and independent holdout inputs.
Automatic A/B stages, including audits and consolidation, require
`ab_before_apply: true`. A local signal can prioritize analysis. Publication still needs the applicable
qualification and publication checks.

### Problem history

Read `current_assessment.problem_history` in the project or Home status.
Approved scheduled work and periodic reviews save changes in the existing
SQLite journal. The project includes eligible imports from Hermes profiles.
The history uses existing capture, reuse and regression detection settings.
It requires no model, new permission or A/B run.

A first-pass problem belongs to one scope, local source and exact version.
The problem ID survives additional feedback. Its evidence records the client,
profile, task family, counted unit and references to original checks or
observations. The rows contain no request or reply text. Count distinct
`unit_id` values for each role, since repeated deliveries may add references.
The journal keeps state changes and evidence hashes separately.
When a checked copy is renamed, the journal retains the existing unit if
the current checks still link it to the same input. A repeat with the same
verdict keeps the pending job or completed attempt. A later check that joins
two previously independent inputs can remove the basis for a repair.
New independent inputs and changed verdicts still trigger reassessment.

- `monitoring` records a signal without enough independent support.
  An unpaired correction cannot establish a regression.
- `confirmed` requires an independent checked failure or repeated problems
  in the same previously passing combination. It identifies an observed
  problem. It cannot establish causation or grant permission to publish.
  A first version can have a checked failure with no known predecessor.
- `withdrawn` means the retained evidence no longer supports the problem.
  Removing a prerequisite can also return a problem to `monitoring`.
- `superseded` means the active version changed. A manual edit alone cannot
  establish that a problem was fixed.

When a version changes or the evidence is withdrawn, the journal retains the
transition history and clears primary references from the inactive record.
A returning version uses its latest eligible predecessor even before a new
verdict arrives. An overlapping source or journal change can defer the write.

Check `basis`, `missing`, `revision` and `age_seconds`. Age starts with the
first saved observation of the problem. A status read may show a more recent
projection with `persisted: false`. It never saves the projection, starts
improvement or changes a skill. Disabling detection or excluding a source
hides its history without treating the problem as fixed.

#### Following a repair

Run `learning.py status PROJECT` and read `current_assessment.problem_history`.
The periodic `report.json` includes the same `overview` and `waiting` lists
under `problem_history`, even when no new skills were selected. The HTML
report shows the problem IDs and versions in shortened form. Use the full
IDs from JSON to match a row to the detailed `problems` in status.

1. Match `source_id`, `name` and `version` to the version assessment.
   The problem belongs to `version`. The current tree is `current_version`.
   After a verified publication, `basis` in the overview keeps the original
   reason for repair. `previous_problem_id` links a recurrence to its parent.
2. Read `job` for the recorded queue or batch delivery. Read `decision`
   for the problem state, the bound lesson or periodic decision, or the
   latest observation of a published repair. A delivered job can leave
   a draft or produce no change. A candidate ID alone cannot confirm a repair.
3. Check `publication_id`, `repair_version` and `results`. The counts cover
   later independent checks on the repair. Zero checks means there is no
   measured first-pass rate. Even a successful observation leaves the
   extra benefit of using the skill unproven. Use the separate controlled
   comparisons to assess that benefit.

The `waiting` list names a pending prerequisite by problem ID and reason.
`data` covers missing support or independent use. `permission` covers a
pin or an operation disabled by the owner. `ab` identifies an independent
comparison required by the proposal or policy, or an incomplete comparison.
`budget` waits for an attempt slot. `review` needs further verification.
Other checks still apply. The report never changes a grant or starts A/B.

#### From a confirmed problem to a repair

A confirmed problem can bind an eligible owner instruction or checked
recovery to one existing Reflect job. The journal keeps the queue or
scheduled item ID and evidence hash. The same receipt cannot also start an ordinary
optimizer run. An approved comparative audit can still check for a regression
and apply its separate rollback rules. New independent facts can reopen
work. An unused instruction can follow the new facts only if its inputs
still match. Replaying a delivery adds no attempt.

Read `improve` on a confirmed problem. `pending_review` means a worker has
yet to consider the evidence. A bound job reports its `queue_id` or
`batch_item_id` and state. Scheduled work can run first without enabling
an after-turn trigger. Choosing one of several related topics with
`work --reflect-topic` uses that topic for the same repair. A later
scheduled pass cannot charge the other topics again for the same evidence.
`done` only describes delivery. Check the lesson and the catalog receipt
for publication. The following reasons explain common waits.

| Reason | Next opportunity |
|---|---|
| `needs_instruction_or_verified_repair` | An eligible instruction or verified recovery becomes available |
| `attempt_budget` | The existing rolling attempt budget admits work |
| `existing_attempt` | A previously prepared attempt finishes or resumes |
| `problem_changed` | Current evidence supports a fresh check of the unused job |
| `pinned` | The owner removes the pin and the same source remains eligible |
| `improvement_disabled` | The existing policy permits background reflection and improvement again |

Reflect receives the defect, skill and version with the already permitted
inputs. Protected checks stay with the evaluator. Before using a model
and before writing, the worker rechecks the evidence and current target.
The usual exact-change checks and catalog verification still apply. While
the catalog checks the replacement, other sessions can update the journal.
Before confirming the replacement, the worker rechecks the problem and its
approved inputs against the original version. It checks again for conflicting
feedback on the same skill or topic. If support was withdrawn or a conflict
now blocks publication, the worker restores the original when the replacement
still belongs to SkillCraft. An interrupted check can resume without another Reflect call.
An owner edit leaves the change for manual review.
With automatic publication disabled, an eligible proposal stays private.
Disabling A/B leaves inferred repairs that require comparison pending.

#### Checking a published repair

The original snapshot becomes `superseded`. Its `repair` entry links the
problem and evidence to an exact candidate, publication and catalog-verified
target. A draft, an unrelated manual edit and a failed catalog check cannot
supply that link. The periodic report includes the same repair states.

| `repair.status` | Meaning |
|---|---|
| `awaiting_use` | Still waiting for independent results on the repaired version |
| `observed` | A fresh first attempt in each affected family passed a check covering the repaired requirement |
| `recurring` | A later result in an affected family required correction or retry, or failed |
| `superseded` | The published snapshot is no longer the current target |

Use the same source, client, profile and task family. The task must start
after publication confirmation. A read alone, an unknown answer, an input
already checked on the predecessor or used in the chain of repairs, and
its normalized copies cannot demonstrate success. An approved automatic
Hermes import can carry a checked result from its originating profile.
Importing a copy adds no independent task. Late feedback can change the
result. The record keeps opaque references and re-evaluates the underlying
observations. A successful use alone cannot
measure the incremental benefit of the change. See the separate version
comparison for that question.

If the earlier file passed validation but the user still had to correct
the answer, another valid file alone cannot prove the repair. Look for
`repair_result_unverified` in the waiting list. The file keeps its own
result. The repair stays at `awaiting_use` until a check covers the defect.
An independent check that detected the original failure can establish
recovery on the same kind of work. Learning compares the declared checks
and their targets. A case ID or a list of files alone is insufficient.
A separate user correction still needs its own
evidence, even if an earlier command or file check failed.

For a reviewed instruction to add a count to a report, Learning can
also check a single labelled count against the verified JSON operation.
For example, two matching rows with the same name produce one distinct
name. The check for “matching rows” expects two, even when the file
contains one name. Learning accepts the labelled line on its own or after
the exact checked output. An ambiguous, missing or changed reply cannot
confirm the repair. To check a reviewed requirement to preserve duplicate
rows, the approved whole-array comparison must verify multiplicity on an
input with duplicates. A dataset of unique rows cannot establish that.
Automatic Hermes sync copies opaque check references. If the user
corrected a checked result while reuse tracking was paused, the next
automatic sync after tracking resumes can match that correction to its
original attempt. A later sync can retract the link when the source
observation expires. The imported lesson remains available. Manual and
paused sync can revoke references. There is no additional model call.

On recurrence, a new problem links back through `recurrence`. The usual
confirmation rule still applies. One weak correction stays under observation.
Its observation IDs and those of repeated training examples are withheld
from ordinary improvement while the independent evidence is insufficient.
For feedback without a task check, Learning compares the complete retained
prompt, answer and correction with the inputs of the published repair.
It checks the source, client, profile, family and original training receipt.
A matching prompt or a clipped preview alone cannot exclude new feedback.
An exact copy costs no additional Reflect attempt and cannot prove success.
Learning rechecks feedback before sending it to the model. If a late check
identifies an input in a prepared request as a copy, the request stops.
The next pass can still select other eligible inputs from that request.
An independent periodic fix can count toward the problem only if its
approved training cases include a case tied to that problem.
A new repair requires fresh eligible evidence and retains the original
pin, review and publication rules. Repeated improvement shares the existing
rolling Reflect attempt budget even when the ordinary schedule or periodic
optimizer goes first. An early request consumes a single slot. Check
`improve.reason` for `attempt_budget`. Recovery of an incomplete publication
and rollback after a protected regression have their own checks.

### Quality rollback

The automatic Learning preset enables `automation.continuous_learning.rollback_on_regression`.
When enabled, improve mode and the approved publication policy allow restoring the
immediate predecessor of a local automatic revision. A protected deterministic check
must pass on all predecessor repeats and fail on all active repeats, the required
A/B comparisons must be complete, and the active version must have no measured
advantage in those comparisons. The candidate must still match the approved
revision, preserve the saved rollback snapshot, and have no owner pin.
The report records a recommended rollback when the evidence qualifies and the
automatic route is unavailable. A completed rollback verifies the restored tree hash.
The candidate records a digest of the frozen selection and audit with the
rollback result. On restart, the worker can use this receipt to finish the
original report and journal even if the approved examples have since changed.
It preserves owner edits, pins and newer publications. When the report still
says `audited`, identical restored bytes alone cannot prove an automatic rollback.
For new selections, the worker also checks the receipt when the saved report
already says `rolled_back`. Older selections can finish the journal from an
existing matching `rolled_back` item. This requires the original review ID,
an automatic publication, a protected regression and a completed rollback.
An earlier recommendation alone does not count.

## Library review

Curator reports local duplicates, catalog name conflicts, frequently shared blocks
that could move into a reference, and overlapping procedures that could merge. The
grouping uses local text overlap with no model calls. Usage reasons distinguish absent
capture, skills outside Learning's selection, observed loads without verified results,
and version-bound corrections or failures that warrant an instruction review.
Missing loads alone leave the reason for non-selection uncertain.

The periodic report includes `curator.observation` and each inventory item's
`checked_outcome` and `problems`. Bound loads identify the enrolled source.
Older or unresolved reads can still protect a package. A monitored or
confirmed defect, a repair awaiting independent use, or a recurring
problem on either current version keeps the pair under review. An
`observed` repair reports the result without granting permission to archive.
With Curator disabled the periodic worker skips this pass. With automatic
A/B disabled it can still recommend a change without running comparisons.

The automatic Learning preset sets `automation.continuous_learning.archive_unused_after_days`
to 90 and enables `merge_covered_skills`. An explicit number of days in an
approved policy takes precedence. Set the days to `null` to disable automatic
archival. Set `merge_covered_skills: false` to limit automatic archival to exact
duplicates. These settings require project improve mode and approved automatic
improvement and publication for both enrolled skills.

Add a `skills` entry to protect a specific skill. For an authored policy, merge
this example into `.skillcraft/learning.json` and re-run
`learning.py enable PROJECT`. With explicit selection, keep the skill's existing
`source`. With `selection: all`, a skill can override
`defaults.protect_from_archive` with `true` or `false`. For built-in managed
enrollments, add the same `skills` entries to
`~/.config/skillcraft/learning-defaults.json`.

```json
{
  "skills": {
    "release-checklist": {"protect_from_archive": true},
    "report-format": {"protect_from_archive": false}
  }
}
```

Protection covers both the explicit `archive` command and automatic removal
during consolidation. Curator reports a `protected_from_archive` blocker
and checks current protection immediately before moving the package.
Learning updates and retention as the replacement remain available.

Curator can archive an unused, unpinned SkillCraft-created package after the
observation window for its catalog-verified, automatically published current
version. The age threshold opens the review. The creation and each applied
revision must have an automatic publication receipt. Curator verifies the
current publication snapshot, including its file modes. It checks for
use across versions and competing catalog names before acting. Its
replacement needs a dated, independently checked first-pass result from
a task that began after publication confirmation and the same
activation metadata and supporting files. For a covered procedure, the replacement
must start with the entire retiring procedure verbatim, followed by a separate
Markdown section. A checked first pass must coincide with an instruction-use
receipt covering that procedure on the same live attempt, source and version
after publication. A different successful task cannot supply the receipt's
timing or source. Partial overlap
or different activation metadata produces a recommendation. Curator skips
comparisons for a package that would take an approved dataset or fixture
away from its configured path, including inputs for another skill.

Before either automatic action, Curator requires `ab_before_apply: true` and approved independent train and
holdout cases for both skills. Each split needs deterministic quality checks and
approved close-negative selection prompts. Run quality A/B on the retained
snapshot, each original role's snapshot, and a clean no-skill baseline, with at
least three repeats per case. Curator verifies quality using the text-only
evaluator and observes native skill loads in separate, isolated single-skill
catalogs on the same positive and negative probes. The native runner receives
only the header and a fixed message after it. This measures each role's
selection coverage. Multi-skill competition is outside the measurement.

The retained snapshot must pass every quality check and every selection probe
for both roles on the approved evaluation harnesses. A complete failed training
comparison permits checking one other structurally eligible replacement on train.
Curator evaluates the first passing replacement on the independent holdout.
A failed holdout, incomplete comparison, or changed approval, package, or evidence
blocks the move. The periodic report records the evaluations and their resource
usage. The archive entry binds the two package hashes to the approved inputs and
the evaluation report hashes. Curator moves the archived package as a whole,
verifies its bytes and modes, and checks the retained package again around the
move. After moving the duplicate, Curator verifies the retained path and
hash in the approved native catalogs. It then rechecks the approved inputs
for both skills and the saved quality and selection reports against the hashes
verified before the move. Curator also rechecks the publication receipt and
snapshot, grant, protection, usage and outstanding problems before completing
the archive. If a check fails it moves the package
back when the original path is free. Use `learning.py restore PROJECT ARCHIVE_ID`
to recover an archived skill, including a prepared move interrupted after
the rename. Returning the same version protects it from another automatic
archive even when the final restore record was interrupted.

The following controls default to `true` in continuous learning. `track_reuse_after_patch`
enables the version-bound metrics. `detect_regressions` enables the field-evidence
signals for prioritizing publication reviews. `reconsider_on_new_evidence` opens an
already reviewed version when its observed evidence changes. `curator` runs library
maintenance within the scheduled review. `semantic_grouping` enables the text-overlap
recommendations for library maintenance.
