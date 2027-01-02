# SkillCraft workflows

See the [configuration reference](configuration.md) for flags, defaults, and
supported combinations.

## Quality A/B

`run_quality_eval.py` creates a new workspace and freezes the inputs, rubric,
settings, and skill or instruction snapshots before running any arms.

```mermaid
flowchart TD
    A["Select the runtime and freeze the evaluation inputs"] --> B{"What is being evaluated?"}
    B -->|Skill| S["Plan a clean baseline and a candidate arm"]
    B -->|Prompt| P["Plan instruction A and B at the same placement"]
    S --> C{"Previous version supplied?"}
    C -->|Yes| D["Add the previous version as a third arm"]
    C -->|No| E["Run the end-to-end pilot"]
    D --> E
    P --> E
    E --> F{"Pilot pipeline complete?"}
    F -->|No| G["Record the failing stage and stop dispatch"]
    F -->|Yes| H["Run the planned repeats in fresh environments"]
    H --> I["Grade observed outputs with deterministic checks"]
    I --> J{"Judge model configured?"}
    J -->|Yes| L["Grade remaining expectations and critique the rubric"]
    J -->|No| K{"Deterministic checks cover every expectation?"}
    K -->|Yes| N["Report paired results, coverage, and errors"]
    K -->|No| M["Record incomplete grading"]
    L --> N
    M --> N
```

Codex and OpenCode can use an independent judge. Hermes file A/B requires
macOS and deterministic grading. A completed negative quality result can pass
the pilot pipeline. A missing artifact or technical failure is reported
separately from a scored task outcome.
See [prompt A/B](prompt-ab-evaluation.md) for instruction placement and
incomplete-pair accounting.

## Description optimization

Codex, OpenCode, and Hermes support the trigger-based `run_loop.py` workflow.
Hermes uses its native skill catalog and isolated macOS profile.

```mermaid
flowchart TD
    A["Group and split trigger cases"] --> B["Use training results to propose descriptions"]
    B --> C["Select on validation and freeze the result"]
    C --> D{"Independent final test available?"}
    D -->|Yes| E["Compare original and selected descriptions once on the final test"]
    D -->|No| F["Report the missing independent test"]
    E --> G{"Quality evaluations supplied?"}
    F --> G
    G -->|Yes| H["Run paired quality regression"]
    G -->|No| I["Report the missing quality regression"]
```

## Learning

Check the [selected Python](configuration.md#python-runtime) before collecting a turn.

```mermaid
flowchart TD
    HOST["Native collector"] --> LOCAL{"Codex request ID or tool result without a possible skill read?"}
    LOCAL -->|Yes| SAME{"Valid package and same checked CPython in this pending turn?"}
    SAME -->|Yes| RECORD["Record local evidence without starting Python again"]
    SAME -->|No| PY{"Selected Python 3.14.0 or newer and package valid?"}
    LOCAL -->|No| PY
    PY -->|Yes| OK["Clear the notice on a new prompt and check Learning eligibility"]
    PY -->|No or unknown| SKIP["Skip Learning and let the task continue"]
    SKIP --> USER{"New failure on a primary prompt with a model context hook?"}
    USER -->|Yes| ASK["Ask the model to tell the user the cause, versions and recovery step"]
    USER -->|No| QUIET["Skip the model notice"]
```

The [native session location](learning.md#automatic-learning-after-activation)
selects the journal for a built-in policy. Authored project configuration
takes precedence. Home collection stops at project boundaries.
The default `selection: all` discovers local skills on each call. Status lists
these targets under `approved_skills`. Explicit lists and legacy source lists
stay closed. Model work follows the scope's automation approval. Root-approved
links can contribute evidence. Scheduled changes to a linked source require
a [separate grant](linked-publication.md) for that exact source.

On the local OpenCode service, the first eligible project turn can activate
Home independently of the project journal.

```mermaid
flowchart TD
    OC["Confirmed OpenCode project turn with a native model"] --> LOCAL{"Private loopback registration matches this server process?"}
    LOCAL -->|Yes| PACKAGE{"Official Git package active in Home and skill path matches?"}
    PACKAGE -->|Yes| MODEL{"Home Location supplies its own model?"}
    MODEL -->|Yes| HOME["Activate the separate Home Learning scope"]
    LOCAL -->|No| DIRECT["Home can activate from a turn in its own Location"]
    PACKAGE -->|No| DIRECT
    MODEL -->|No| DIRECT
```

For an explicitly enrolled Hermes profile, `status` suggests commands for
the owner to review. Reading status leaves both approvals unchanged.

```mermaid
flowchart TD
    H["Compare shared and profile approvals with the current policy"] --> S{"Both stale?"}
    S -->|Yes| R["Suggest --refresh-profile to preserve the import choice"]
    S -->|No| A{"Shared approval current?"}
    A -->|No| B["Suggest shared enable first"]
    A -->|Yes| C{"Profile approval current?"}
    B --> C
    C -->|Yes| D["Leave the profile untouched"]
    C -->|No| E["Suggest profile enable with --auto-import only for a recorded opt-in"]
```

```mermaid
flowchart TD
    A["Find the closest learning configuration"] --> PR{"Project configuration found?"}
    PR -->|Yes| PEN{"Enabled and enrolled?"}
    PEN -->|Yes| PJ["Use project journal and policy"]
    PEN -->|No| DISABLED["Skip Learning; disabled config blocks home fallback"]
    PR -->|No| DEFAULTS{"Activated native scope with built-in Learning?"}
    DEFAULTS -->|Project| PJ
    DEFAULTS -->|Home| HJ
    DEFAULTS -->|No| HB{"Authored home fallback applies before a project boundary?"}
    HB -->|Yes| HJ["Use home journal and policy"]
    HB -->|No| B["Skip Learning"]
    PJ --> SEL{"Selection mode"}
    HJ --> SEL
    SEL -->|explicit or legacy sources| D["Use the enrolled skill list"]
    SEL -->|all by default| E["Discover local skills and apply exclusions"]
    E --> SOURCE_PIN{"Source pinned for this ID?"}
    SOURCE_PIN -->|Yes| EXACT_SOURCE["Keep only the verified path in the pin"]
    SOURCE_PIN -->|No| UNIQUE_SOURCE{"Complete search for this ID and one eligible target?"}
    UNIQUE_SOURCE -->|No| OMIT_SOURCE["Omit this ID and check again on the next scan"]
    UNIQUE_SOURCE -->|Yes| LINKS["Keep approved links separate from local automation"]
    EXACT_SOURCE --> LINKS
    OMIT_SOURCE --> LINKS
    LINKS --> P{"Home scope with an active or configured Hermes profile?"}
    D --> P
    P -->|Yes| Q["Use that profile's Hermes skills directory"]
    P -->|No| F
    Q --> F
    F --> INTAKE{"Capture and matching source allowed?"}
    INTAKE -->|Excluded source, including disputed reads| SKIP_EXCLUDED["Discard the pending prompt and block OpenCode replay"]
    INTAKE -->|Capture disabled| WAIT
    INTAKE -->|Completed Codex or OpenCode chat| G["Record observations and bind verified feedback to the skill version"]
    INTAKE -->|Desktop gaps on resume, Submit or Stop| GAP{"Verified rollout, approved turn workspace and completed request?"}
    INTAKE -->|Codex exec inventory or write timeout| CLI_RETRY{"Prior Submit reservation, unchanged approval and same rollout?"}
    CLI_RETRY -->|Matching typed prompt and confirmed terminal answer| TEXT_ONLY
    CLI_RETRY -->|Missing or conflicting evidence| WAIT
    INTAKE -->|Desktop Submit with busy journal or missing receipt| LIVE_SCOPE{"Verified live turn, approved workspace and scheduler registration?"}
    LIVE_SCOPE -->|Yes| PENDING_TURN["Hold the provider in the private registry using only turn metadata"]
    LIVE_SCOPE -->|No| WAIT
    PENDING_TURN -->|Matching Stop, one bounded retry if its scan has no receipt| RELEASE_ONE
    GAP -->|Moved workspace or voice thread| SCOPED{"Root composer text with matching turn metadata and no conflicting capture receipt?"}
    SCOPED -->|Yes| TEXT_ONLY
    SCOPED -->|No| WAIT
    GAP -->|Same workspace, ordinary source| TEXT_ONLY["Fill missing text once for task planning without crediting tools or feedback"]
    GAP -->|No| WAIT
    INTAKE -->|Completed Hermes chat| H["Record observations and verified feedback in the profile journal"]
    INTAKE -->|Confirmed cancellation| CANCEL["Record abandonment without a completed task"]
    G --> TRACK{"Local reuse tracking allowed?"}
    H --> TRACK
    TRACK -->|Yes| ATTEMPT["Store one native attempt with read receipts and actions"]
    ATTEMPT -.->|Direct live receipts| LIVE_TIMES["Record available turn boundaries and usage once"]
    LIVE_TIMES -.->|Codex CLI or Desktop| ALIGN{"Same boot, client and provider with matching clocks and timed events?"}
    ALIGN -->|Yes| ALIGNED["Compare completed turns and final answer deliveries separately"]
    ALIGN -->|No| UNALIGNED["Keep native observations without inferring overlap"]
    LIVE_TIMES -.-> REQUEST_STATS["Report local request timing and missing signals in status"]
    ATTEMPT --> VERDICT{"Independent check or explicitly linked feedback?"}
    ATTEMPT -.-> SELECT_STATUS{"Live inventory and a confirmed change of reads or exact repeat?"}
    SELECT_STATUS -->|Yes| EXPOSURE{"Description hidden on this opportunity?"}
    EXPOSURE -->|Yes| INVISIBLE["Report a visibility gap"]
    EXPOSURE -->|Shown or unknown| HYPOTHESIS["Report a possible selection error with its visibility in status"]
    SELECT_STATUS -->|No| NO_SIGNAL["Leave selection undecided"]
    VERDICT -->|Yes| RESULT["Append a task verdict and preserve earlier attempts"]
    VERDICT -->|No| UNKNOWN["Leave the task outcome unknown"]
    RESULT --> ATTR{"Exactly one known source and version?"}
    ATTR -->|Yes| EXACT["Record the checked outcome for the loaded version"]
    ATTR -->|No| JOINT["Keep only a task result"]
    ATTEMPT -.-> ASSESS["Match the retained delivery to checks and independent Reflect verdicts"]
    ASSESS --> MORE{"Scheduled background pass, evidence gap and explicit judge permission?"}
    MORE -->|No| CURRENT_ESTIMATE["Report loads, supported applications, outcomes and uncertainty separately"]
    MORE -->|Yes| READY_JUDGE{"Exact local snapshot, unprotected pair, approved runner and both budgets?"}
    READY_JUDGE -->|Prompt over 128,000 bytes or full daily limit| NEXT_JUDGE["Skip without charging and consider later jobs"]
    NEXT_JUDGE --> CURRENT_ESTIMATE
    READY_JUDGE -->|Masked JSON, ambiguous decoding or missing requirements| CURRENT_ESTIMATE
    READY_JUDGE -->|Temporary exhaustion| CURRENT_ESTIMATE
    READY_JUDGE -->|Yes| CLEAN_JUDGE{"Fresh text-only context confirmed by the adapter?"}
    CLEAN_JUDGE -->|No| CURRENT_ESTIMATE
    CLEAN_JUDGE -->|Yes| ASK_STEP["Assess one skill in a fresh text-only request and check citations"]
    ASK_STEP -->|Recheck evidence and consent| STEP_NOTE["Bind error, avoidable work and improvement hypotheses to the checked evidence"]
    STEP_NOTE --> RECONCILE_CHECKS["Keep observed outcomes separate. Flag conflicts and count the task once"]
    ASSESS -.->|Previously judged work| RECONCILE_CHECKS
    RECONCILE_CHECKS --> CURRENT_ESTIMATE
    CURRENT_ESTIMATE --> OBS_ONLY["Report keep, monitor or improve. No automatic action from status"]
    ASSESS -.->|Complete saved verification pairs| PUBLISHED_PAIRS["Report publication deltas separately from later observations"]
    PUBLISHED_PAIRS --> OBS_ONLY
    ASSESS -.->|Read only| OBSERVED_PROBLEMS["Project first-pass problems for the enrolled versions"]
    OBSERVED_PROBLEMS --> OBS_ONLY
    INTAKE -->|Completed A/B or reviewed feedback| I["Import verified evidence for the matching runs"]
    INTAKE -->|Selected history from any caller| HISTORY{"Approved project and profile for this source?"}
    HISTORY -->|No| HISTORY_STOP["Reject before saving"]
    HISTORY -->|Yes| HISTORY_NATIVE["Read local Codex, OpenCode V2 or Hermes turns with native IDs"]
    HISTORY_NATIVE --> HISTORY_CHECK{"Selection complete and in scope?"}
    HISTORY_CHECK -->|No| HISTORY_STOP
    HISTORY_CHECK -->|Yes| HISTORY_FILTER["Check holdouts in original and decoded text, enforce exclusions and mask private values before clipping"]
    HISTORY_FILTER -->|Preview| HISTORY_COUNTS["Return counts without retention or Reflect"]
    HISTORY_FILTER -->|Save or run| HISTORY_SAVE["Deduplicate by source and profile, refresh full-source checks for unchanged imports under the project lock"]
    HISTORY_SAVE -->|Save| HISTORY_LATER["Leave eligible work queued without advancing live activity"]
    H --> J{"Automatic forwarding enabled or manual import requested?"}
    H --> PROFILE_TASKS{"Project and profile approved, no A/B, and task Reflect due?"}
    PROFILE_TASKS -->|Yes| PROFILE_WAKE{"Original locations, selected journal and approvals current before lock, after lock and at handoff?"}
    PROFILE_WAKE -->|Yes| PROFILE_ORIGIN{"Same directories and inherited lock at child startup?"}
    PROFILE_ORIGIN -->|No| PROFILE_DEFER
    PROFILE_ORIGIN -->|Yes| PROFILE_INTENT{"Purpose of the inherited Hermes wake?"}
    PROFILE_INTENT -->|Missing| PROFILE_DEFER
    PROFILE_INTENT -->|Approved work| PROFILE_FILE{"Same journal before and after opening SQLite?"}
    PROFILE_FILE -->|Yes| PROFILE_BATCH["Review ordinary tasks in the active profile journal"]
    PROFILE_FILE -->|No| PROFILE_DEFER
    PROFILE_WAKE -->|No| PROFILE_DEFER["Leave work pending for a fresh wake"]
    PROFILE_DEFER -->|Standard timer and different file| PROFILE_RENEW{"Explicit renewal and new activity for this journal?"}
    PROFILE_RENEW -->|No| PROFILE_WAIT["Wait for the selected journal"]
    PROFILE_RENEW -->|Yes| PROFILE_TRANSFER["Pass the held lock to a fresh timer and check remaining delays"]
    PROFILE_TRANSFER --> PROFILE_WAKE
    PROFILE_TASKS -->|Interrupted task after withdrawal| PROFILE_RESTORE{"Original private journal and withdrawal confirmed?"}
    PROFILE_RESTORE -->|Yes| PROFILE_ORIGIN
    PROFILE_RESTORE -->|No| PROFILE_DEFER
    PROFILE_INTENT -->|Local recovery| PROFILE_WITHDRAWN{"Withdrawal confirmed under lock and after waits for the selected item?"}
    PROFILE_WITHDRAWN -->|Yes| PROFILE_RECOVER["Recover one item in the same journal and commit under the enrollment lock"]
    PROFILE_RECOVER -->|More items| PROFILE_WITHDRAWN
    PROFILE_WITHDRAWN -->|Restored or unreadable| PROFILE_DEFER
    PROFILE_BATCH --> REFLECT
    J -->|No| K["Keep evidence in the Hermes profile journal"]
    J -->|Yes, with shared enrollment| PROFILE_ID{"Copy of a journal already bound to another location?"}
    PROFILE_ID -->|Yes| SKIP_COPY["Skip this delivery and preserve any source deletions"]
    PROFILE_ID -->|No| L["Import feedback only when scope, source, skill version, and completed turn match"]
    PROFILE_ID -->|No, both scopes use automation| HERMES_NOTE{"Clipped version-bound correction missing a matching receipt?"}
    HERMES_NOTE -->|Yes| K
    HERMES_NOTE -->|No| U["Import completed observations and distinguish corrections by version, case and retained text"]
    U --> MIRROR["Reconcile approved profile receipts by original attempt ID"]
    MIRROR -->|Interrupted automatic sync| RETRY_PROFILE["Retry on resume of the same session"]
    U --> UQ{"Owner-approved deterministic case or proof?"}
    UQ -->|No| UD["Keep unbound observations for optional reflection"]
    UQ -->|Yes| OBS["Admit checked observation for creation"]
    G --> JOURNAL["Shared journal"]
    G --> HOME_ROUTE{"Proven home skill and portable project correction?"}
    U -->|Automatic sync with profile approval| HOME_ROUTE
    HOME_ROUTE -->|Yes| HOME_BG{"Project, owner and any Hermes profile allow capture and background work?"}
    HOME_BG -->|Yes| HOME_OPEN{"Grants still current on opening and after the writer lock?"}
    HOME_OPEN -->|Yes| HOME_STAGE["Stage the source receipt and owner queue together"]
    HOME_OPEN -->|No| HOME_PENDING
    HOME_STAGE --> HOME_COMMIT{"All grants valid before this commit attempt?"}
    HOME_COMMIT -->|No| HOME_PENDING["Roll back both journals and keep the correction pending"]
    HOME_COMMIT -->|Yes| HOME_WRITE{"Commit succeeded?"}
    HOME_WRITE -->|Reader blocked it, retry possible| HOME_COMMIT
    HOME_WRITE -->|Wait expired| HOME_PENDING
    HOME_WRITE -->|Yes| HOME_LESSON["Record delivery once and recheck before waking the owner"]
    HOME_BG -->|No| HOME_PREVIEW["Keep authorized capture and the reason in the project"]
    HOME_ROUTE -->|Attribution or rule unresolved| HOME_PREVIEW
    HOME_LESSON --> HOME_LIVE{"Outbox, approvals and version still valid before the call or retry?"}
    HOME_LIVE -->|No| HOME_STOP["Stop and release only the unstarted attempt"]
    HOME_LIVE -->|Yes| JOURNAL

    I --> JOURNAL
    L --> JOURNAL
    UD --> JOURNAL
    OBS --> JOURNAL
    JOURNAL --> M["Event-driven Reflect checkpoints each 10 messages, completed turns or completed tool calls"]
    JOURNAL --> CODEX_GOAL{"Native Goal creation tied to a typed owner request?"}
    CODEX_GOAL -->|Yes| CODEX_CHECKPOINT{"Pause or completion and matching terminal result?"}
    CODEX_CHECKPOINT -->|Pending| CODEX_WAIT["Recheck the bound rollout on a later callback or idle tick"]
    CODEX_WAIT --> CODEX_CHECKPOINT
    CODEX_CHECKPOINT -->|Yes| CODEX_CURRENT{"Project, Home and rollout still eligible after journal waits?"}
    CODEX_CURRENT -->|No| CODEX_HOLD["Keep the checkpoint out of the task and follow-up context"]
    CODEX_CURRENT -->|Yes| CODEX_REVIEW["Make the result eligible on the original request"]
    CODEX_REVIEW --> WORKER
    JOURNAL --> WORKER{"Background analysis permitted?"}
    WORKER -->|No| WAIT
    WORKER -->|Yes| AUTO{"Scheduled automation configured?"}
    WORK["Explicit work command"] --> WORKER
    HISTORY_SAVE -->|Run| HISTORY_QUEUE["Process only the selected queue with the enrolled runtime and budget"]
    HISTORY_QUEUE -->|Ready| REFLECT
    HISTORY_QUEUE -->|Scheduled work due or budget full| HISTORY_WAIT["Report deferral and resume on retry"]
    HISTORY_FILTER -->|Reflect repeated| HISTORY_PAIRS["Compare selected requests with their own final answers"]
    HISTORY_PAIRS --> HISTORY_LESSONS["Save supported lessons with paired citations"]
    HISTORY_LESSONS --> HISTORY_QUEUE
    HISTORY_QUEUE -.-> HISTORY_RESULT["With --json report queue and candidate outcomes separately"]
    HISTORY_RESULT -.-> HISTORY_RECHECK["Automatic writes require a fresh profile and owner instruction check"]
    JOURNAL --> NATIVE_PROOF{"Approved native artifact check with an attributed write?"}
    NATIVE_PROOF -->|Yes| REPAIRS{"Two matching repair episodes from independent inputs?"}
    REPAIRS -->|Yes| EXPERIENCE["Queue one hypothesis under the ordinary Reflect budget"]
    REPAIRS -->|No| SINGLE_REPAIR{"One verified repair on an existing skill with improvement approved?"}
    SINGLE_REPAIR -->|Input to output| CHECK_ONLY["Compare the exact check and record at most a private hypothesis"]
    SINGLE_REPAIR -->|Fixed expected value| FIXED_NOTE["Record the missing independent check locally without a model"]
    FIXED_NOTE --> REFLECT_REPORT
    SINGLE_REPAIR -->|No| WAIT_REPAIR["Wait for independent evidence"]
    CHECK_ONLY --> REFLECT_REPORT
    EXPERIENCE --> REFLECT
    REFLECT -->|Verified-repair hypothesis| EXPERIENCE_DRAFT{"experience_auto_apply enabled for this topic and skill?"}
    EXPERIENCE_DRAFT -->|No| PREVIEW
    EXPERIENCE_DRAFT -->|Yes and ab_before_apply true| EXPERIENCE_CHECK["Check gain, protected cases, and natural selection on the exact candidate"]
    EXPERIENCE_CHECK -->|Pass with current authority and evidence| EXISTING
    EXPERIENCE_CHECK -->|Fail| PREVIEW
    JOURNAL --> CONTINUOUS{"Continuous Learning approved and enabled by the owner?"}
    CONTINUOUS -->|Yes| SIGNAL{"Complex work, follow-up, checked result or skill gap?"}
    CONTINUOUS -->|No| DUE
    SIGNAL -->|Yes| QUEUE["Persist turn or correction once"]
    QUEUE --> DUE
    CONTINUOUS -->|Yes| BACKGROUND{"Background work and scheduler enabled?"}
    BACKGROUND -->|No| WAIT
    BACKGROUND -->|Yes| REGISTER["Register the canonical scope and journal"]
    NATIVE_HOME["Trusted native inventory includes Home"] --> HOME_POLICY{"Shared Home scheduling approved and enabled?"}
    HOME_POLICY -->|No| WAIT
    HOME_POLICY -->|Yes| KEEP_HOME["Restore a missing Home entry and preserve the idle clock"]
    KEEP_HOME --> SYSTEM
    MACSTART["First trusted macOS plugin launch"] --> CHOICE{"User enables autonomous mode?"}
    CHOICE -->|No or dismissed| TIMER
    CHOICE -->|Yes| INSTALLJOB["Install shared agent and verify first tick"]
    UPGRADE["Marketplace replaces an enabled Codex package"] -->|Registered job detects a newer version| NOTICE["Notify once. Review hooks and start a fresh turn"]
    NOTICE --> UPDATEJOB["Trusted plugin starts after a plugin or Node update"]
    UPDATEJOB -->|Previously opted in| INSTALLJOB
    INSTALLJOB -->|Refresh fails| RESTOREJOB["Verify previous job and check refresh status before retrying"]
    INSTALLJOB --> OPTIONAL_OC["Verify compatible OpenCode bundle and Node.js 22+ separately"]
    OPTIONAL_OC -->|Changed inputs| LOCKED_OC["Rebuild with verified locked dependencies from the plugin or registered OpenCode"]
    LOCKED_OC -->|Unavailable| OC_LOCAL["Defer only work requiring the local OpenCode runner"]
    OPTIONAL_OC -->|Node unavailable| OC_LOCAL
    INSTALLJOB --> SYSTEM
    REGISTER --> SYSTEM{"macOS login agent selected?"}
    SYSTEM -->|Yes| VERIFYJOB{"Verified copy and recent successful check?"}
    VERIFYJOB -->|Yes| TICK["scheduler-tick at login and every minute"]
    VERIFYJOB -->|No| ALERT["Notify once per outage"]
    ALERT --> SAFEJOB{"Verified private runtime and interpreter available?"}
    SAFEJOB -->|Yes| STANDBY["Use the shared timer with the login job environment"]
    STANDBY --> CHECKPATH
    SAFEJOB -->|No| WAIT
    TICK -->|Last installation gone on consecutive checks| REMOVEJOB{"User confirms removal and still absent?"}
    REMOVEJOB -->|Yes| UNLOAD["Unload job and preserve journals"]
    REMOVEJOB -->|No| TICK
    SYSTEM -->|No| TIMER["Idle timer or one explicit scheduler-tick"]
    TIMER --> CHECKPATH
    CHECKPATH -->|Unfinished publication| RECOVERY_GRANT{"Publication approval after checking both grants for connected Hermes?"}
    RECOVERY_GRANT -->|Unreadable or incomplete| RECOVERY_WAIT["Keep the pending operation and recheck on a later pass"]
    RECOVERY_GRANT -->|Approved| RECHECK
    RECOVERY_GRANT -->|Withdrawn, preview| PREVIEW_RECOVERY["Report a pending local check without writing"]
    RECOVERY_GRANT -->|Withdrawn, task or creation| RECOVERY_SLOT{"Withdrawal still confirmed under target and candidate locks?"}
    RECOVERY_SLOT -->|No or unknown| RECOVERY_WAIT
    RECOVERY_SLOT -->|Yes| RESTORE_TASK["Undo only a verified unfinished publication"]
    RECOVERY_GRANT -->|Withdrawn, local revision| SWAP{"Journal, intent and exchange receipts match?"}
    SWAP -->|No or owner changed the directory| BLOCKEDSWAP["Preserve both copies for inspection"]
    SWAP -->|Verified exchange| RECOVERY_SWAP{"Withdrawal still confirmed under the exchange lock?"}
    RECOVERY_SWAP -->|Yes| RESTORESWAP["Restore the previous revision without calling a model"]
    RECOVERY_SWAP -->|No or unknown| RECOVERY_WAIT
    SWAP -->|Verified before exchange| STOPSWAP["Stop the pending revision without publishing"]
    TICK --> CHECKPATH{"Registered directory validation"}
    CHECKPATH -->|Project directory missing| ROOTPROBE["Keep journal and queue, back off project checks"]
    ROOTPROBE -->|Probe due or renewed enrollment| CHECKPATH
    CHECKPATH -->|Project replaced or return unverified| CONFIRMROOT["Pause Learning and keep existing history"]
    CONFIRMROOT -->|Original directory returns or owner confirms the same restored project| CHECKPATH
    CHECKPATH -->|Link loop or file in place of a project or profile parent| INVALIDPATH["Skip this scope and keep the retry deadline and failure count"]
    CHECKPATH -->|Temporary I/O error| PATHRETRY["Defer this scope and retry later"]
    CHECKPATH -->|Valid| RECHECK{"Current approval, quiet interval since live activity and lock available?"}
    RECHECK -->|Another timer holds the lock| TIMER_BUSY["Report timer_busy for this pass and preserve the last decision and wait time"]
    RECHECK -->|Other condition unmet| WAIT
    RECHECK -->|Yes| TIMING_SCOPE{"Hermes directories and journal still match before foreground timing?"}
    TIMING_SCOPE -->|Changed| SKIP_DECISION["Skip the stale decision and preserve the registration"]
    TIMING_SCOPE -->|Match or other client| TURN_SCOPE{"Scoped Desktop turn with current approval at its working directory?"}
    TURN_SCOPE -->|Approved or ordinary turn| NATIVE_END{"Verified end for an exact live Codex turn in the journal or registry?"}
    TURN_SCOPE -->|Local opt-out or new owner| RELEASE_ONE
    TURN_SCOPE -->|Temporary policy read error| HOLD
    TURN_SCOPE -->|Older unbound entry| BOUNDED_HOLD["Keep the hold until Stop, restart or timeout without opening the rollout"]
    BOUNDED_HOLD --> PROVIDER
    NATIVE_END -->|Yes| RELEASE_ONE["Ignore only that hold without recording an outcome"]
    NATIVE_END -->|No| PROVIDER{"Clear of live turns, throttling and recent provider failures?"}
    RELEASE_ONE --> PROVIDER
    TICK -.-> SAVE_SCOPE{"Same Hermes selection under the registry lock?"}
    SAVE_SCOPE -->|Changed| SKIP_DECISION
    SAVE_SCOPE -->|Match or other client| SAVE_TICK["Record the scheduler decision"]
    PROVIDER -->|Conflict, unknown provider during a hold or temporary journal read failure| HOLD["Keep the queue and first deferral time without spending an attempt"]
    HOLD -->|Active user| ROTATE["Vary the next check and share it across waiting projects"]
    ROTATE --> RECHECK
    HOLD -->|Other holds| RECHECK
    PROVIDER -->|Yes| CAPACITY{"Comparable interactive timing under background load?"}
    CAPACITY -->|Unknown| ONE_SLOT["One slot per competing route"]
    CAPACITY -->|Slow or delay still pending| COOL["One slot and a bounded delay reduced by time already waited"]
    CAPACITY -->|Healthy| RECOVERED{"No recent slowdown or three independent comparable turns under load since each slowdown?"}
    RECOVERED -->|No| ONE_SLOT
    RECOVERED -->|Yes| TWO_SLOTS["Allow two on a known route"]
    ONE_SLOT --> ROOM{"Start allowed now with the current worker count?"}
    TWO_SLOTS --> ROOM
    COOL --> ROOM
    ROOM -->|No| HOLD
    ROOM -->|Yes| WAKE_APPROVED{"Still approved and, for Hermes, same directories, journal and worker lock before reading the idle clock?"}
    WAKE_APPROVED -->|No| WAIT
    WAKE_APPROVED -->|Yes| QUIET{"Still idle, past the retry deadline and clear of currently approved live turns?"}
    QUIET -->|Yes| JOURNAL_APPROVED{"Ordinary worker approved under lock and after opening its journal?"}
    JOURNAL_APPROVED -->|Yes| DUE
    JOURNAL_APPROVED -->|No| WAIT
    QUIET -->|No| WAIT
    QUIET -.->|Every automatic call and retry| BG_CHECK{"Current approval and no competing user turn?"}
    DIRECT_WAKE["Native event"] --> NATIVE_JOURNAL{"Worker approved under lock and after opening its journal?"}
    NATIVE_JOURNAL -->|No| WAIT
    NATIVE_JOURNAL -->|Yes| NATIVE_TIMER{"Scheduler enabled?"}
    ROUTED_WAKE["Approved Home transfer"] --> NATIVE_TIMER
    NATIVE_TIMER -->|No| BG_CHECK
    NATIVE_TIMER -->|Yes| NATIVE_APPROVAL{"Is the wake still approved, even if registration is pending?"}
    NATIVE_APPROVAL -->|No| WAIT
    NATIVE_APPROVAL -->|Yes| BG_CHECK
    BG_CHECK -->|Approval lost| BG_STOP["Stop before sending"]
    BG_CHECK -->|Required local OpenCode runner unavailable| OC_LOCAL
    OC_LOCAL -->|Next eligible pass| RECHECK
    BG_CHECK -->|Active or uncertain| BG_HOLD["Keep the item and release the database writer"]
    BG_HOLD -->|Recheck without new input| BG_CHECK
    BG_CHECK -->|Text-only Codex call| TEXT_CHECK{"Fresh thread with tool isolation confirmed?"}
    TEXT_CHECK -->|No| TEXT_STOP["Report preflight error before admission"]
    TEXT_CHECK -->|Yes| BG_SLOT
    BG_CHECK -->|Other client or file workflow ready| BG_SLOT{"Provider slot available after rechecking current load?"}
    BG_SLOT -->|No| BG_HOLD
    BG_SLOT -->|Yes| BG_BUDGET{"Attempt still available?"}
    BG_BUDGET -->|No| BG_PENDING["Resume the same item when budget returns"]
    BG_PENDING --> RECHECK
    BG_BUDGET -->|Changed demand| BG_HOLD
    BG_BUDGET -->|Yes| BG_ADMIT["Grant submission and hold the slot until the client finishes"]
    BG_ADMIT --> BG_TIMES
    BG_ADMIT -->|Completed text-only Codex turn with tool activity or an incomplete stream| TEXT_ERROR["Reject the result and retain the attempt"]
    RECHECK -->|Automatic lesson retry| FOLLOWUP
    REFLECT -->|OpenCode service not discovered before first call| OSWAIT["Keep task pending and release the unused attempt"]
    REFLECT -->|Codex version check interrupted or timed out before launch| OSWAIT
    REFLECT -->|Sustained blank Codex output after text| STOP_BLANK["Interrupt, keep the attempt and ignore late answers"]
    STOP_BLANK -->|Review required, no automatic retry| WAIT
    OSWAIT --> SERVICE_RETRY{"Retry transient errors?"}
    SERVICE_RETRY -->|Yes, after backoff| RECHECK
    SERVICE_RETRY -->|No| WAIT
    RETRY["Automatic recovery or work --retry-lesson ID"] --> ELIGIBLE{"Original unresolved task suggestion, same policy and live evidence?"}
    ELIGIBLE -->|Yes, first retry| REFLECT
    ELIGIBLE -->|No or already retried| WAIT
    TOPIC["work --reflect-topic TOPIC"] --> FOCUS["Review one pending topic and stage its draft"]
    FOCUS --> PREFLIGHT
    AUTO -->|No| REV["Ordinary revision worker; model calls need approved per-skill inputs and evidence"]
    AUTO -->|Yes| DUE{"Daily or configured interval due, catch-up available, checked pair ready, or resuming?"}
    DUE -->|No| FOLLOWUP{"Still enrolled before scanning for automatic follow-up work?"}
    FOLLOWUP -->|No or unreadable| KEEP_FIRST["Keep the previous result and leave unclaimed work pending"]
    KEEP_FIRST --> WAIT
    FOLLOWUP -->|Yes| EARLY{"Pending signal or lesson and early budget available?"}
    EARLY -->|No| WAIT["Keep the evidence and schedule"]
    EARLY -->|Yes| CLAIM{"Approval current after lock waits and before committing the claim?"}
    CLAIM -->|No or unreadable| KEEP_FIRST
    CLAIM -->|After-turn task| PAIR_INPUTS
    CLAIM -->|Lesson retry| RETRY
    DUE -->|Yes| SCAN["Rank ready candidates and admit one per skill within the batch limit. For a fresh creation from sessions, check the holdout against author training rows"]
    SCAN --> PAIR_INPUTS{"Cross-session comparison with eligible turns and unchanged summaries after waiting?"}
    PAIR_INPUTS -->|Yes| PAIRS["Compare procedures with grounded quotes"]
    PAIR_INPUTS -->|No comparison needed| ANY
    PAIR_INPUTS -->|Changed input| RECHECK_GROUP["Recheck eligible work before recording local tasks"] --> ANY
    PAIR_INPUTS -->|Project approval lost| KEEP_FIRST
    QUEUE -.->|Tracking enabled| ENQUEUED["Remember original queue time"]
    SCAN -.->|Tracking enabled| ENQUEUED
    REFLECT -.->|Measured runner launches| BG_TIMES["Associate each dispatch and retry with its job"]
    ENQUEUED -.->|Same boot| BG_TIMES
    BG_TIMES -.-> BG_RESULT["Finish pending worker writes before saving measurements separately"]
    BG_RESULT -.-> BG_SAVE{"Same journal and route approvals through lock waits, writes and final check?"}
    BG_SAVE -.->|Yes| REQUEST_STATS
    BG_SAVE -.->|Lost, unreadable or timed out| BG_SKIP["Roll back unfinished samples and links. Keep results and attempt counts"]
    PAIRS --> ANY{"Any eligible batch items?"}
    ANY -->|No| EMPTY["Record an empty scan and keep previously issued attempts"]
    PASS_END["Completed scheduled pass, including an empty scan"] --> PROSPECT{"Later tasks approved, strict A/B, capture and background allowed?"}
    PROSPECT -->|No| WAIT
    PROSPECT -->|Yes| PUBLISHED{"Catalog confirmed, live source and required snapshots match?"}
    PUBLISHED -->|No| NO_WINDOW["No sampling window for this version"]
    PUBLISHED -->|Yes| WINDOW["Open a prospective window or preserve the existing one under the same grant"]
    WINDOW --> LATER_TASK{"New live session, first complete text task and exact published read?"}
    LATER_TASK -->|No| OBSERVE_ONLY["Keep eligible observations and report exclusions"]
    LATER_TASK -->|Yes| RESERVE["Reserve the task and exclude related training inputs"]
    RESERVE --> INDEPENDENT{"Still approved, clear of protected cases and confirmed distinct by the original inputs?"}
    INDEPENDENT -->|No| OBSERVE_ONLY
    INDEPENDENT -->|Yes| SAMPLE_READY["Keep one ready task per publication, client and profile"]
    SAMPLE_READY --> LATER_CHECK{"Same task, grant, snapshots and route, with budget for the group?"}
    LATER_CHECK -->|No| LATER_WAIT["Defer unstarted work or report the exclusion"]
    LATER_CHECK -->|Yes| LATER_SOLVE["Reserve calls and bytes. Use fresh text-only sessions with no skill, published and any previous instructions"]
    LATER_SOLVE -->|Complete| LATER_GRADE["Shuffle labels independently. Grade only the request and answers"]
    LATER_SOLVE -->|Interrupted after admission| LATER_COST["Keep the charge and stop without a retry"]
    LATER_GRADE -->|Approval lost or incomplete| LATER_COST
    LATER_GRADE -->|Still eligible| LATER_RECORD["Save paired grades, unknowns and costs separately from observations"]
    LATER_RECORD --> OBS_ONLY
    ANY -->|Yes, session reflection| REFLECT["Extract a reusable lesson and check existing skill coverage"]
    REFLECT -->|Recover an issued request| RECEIPT_MATCH{"Approval current and finalized result matches the lesson and request?"}
    RECEIPT_MATCH -->|Yes| LESSON
    RECEIPT_MATCH -->|Incomplete or mismatched| REFLECT_BLOCKED["Keep any local charge and hold the unresolved inputs across model changes"]
    REFLECT -->|No approved model before dispatch| REFLECT_WAIT["Recheck eligible work on a later approved schedule"]
    REFLECT -->|First task request or follow-up| TASK_ADMISSION{"Still eligible after waiting, including a fresh check for copies of held tasks?"}
    TASK_ADMISSION -->|No| TASK_WITHHELD["Withhold request and preserve any earlier admission"]
    TASK_WITHHELD --> REFLECT_REPORT
    TASK_ADMISSION -->|Yes| SAME_INPUT["Compare distinct outcomes for one input and cite it at most once"]
    REFLECT -->|Exhausted failure or unusable answer| REFLECT_BLOCKED
    REFLECT_BLOCKED --> REFLECT_REPORT["Record the queue outcome and lesson decision separately"]
    REFLECT_WAIT --> REFLECT_REPORT
    RECEIPT_MATCH -->|Approval withdrawn| BG_STOP
    SAME_INPUT --> LESSON{"Inspectable work, checked transformation, demonstrated correction, repeated success or persistent owner correction?"}
    LESSON -->|No; one-off, duplicate, unresolved| PREVIEW
    LESSON -->|Yes| SEARCH_COMPLETE{"Can the catalog rule out a hidden conflict for this name?"}
    SEARCH_COMPLETE -->|No| PREVIEW
    SEARCH_COMPLETE -->|Yes| COVERAGE["Check existing coverage and clarify or create a lesson"]
    COVERAGE -->|Task draft missing all examples| REQUOTE{"Eligible text suggestion, same evidence and approved retry?"}
    REQUOTE -->|Yes, at most once| RETRY
    REQUOTE -->|No| PREVIEW
    COVERAGE -->|Task skipped| NO_TASK_EDIT["Keep the reason for skipping and wait for new evidence"]
    COVERAGE -->|Several matches with examples| CHOOSE{"One owner after a focused comparison?"}
    CHOOSE -->|Unclear| PREVIEW
    CHOOSE -->|Local| TASK_CHECK
    COVERAGE -->|One local match, body omitted, name empty or identical| CONTEXT{"Examples, approval, budget and unchanged source verified?"}
    CONTEXT -->|No| PREVIEW
    CONTEXT -->|Yes| COMPARE_ONE{"One fresh decision with complete instructions and checked version"}
    COMPARE_ONE -->|Unique exact edit, name empty or identical| TASK_CHECK
    COMPARE_ONE -->|Skip, conflict or incomplete| PREVIEW
    COVERAGE -->|Unbound task draft, no matches, catalog incomplete| PAGES{"Approved comparison and checked examples?"}
    PAGES -->|No| PREVIEW
    PAGES -->|Yes| CHECK_PAGE{"Compare the next page of current local instructions"}
    CHECK_PAGE -->|Budget full| WAIT_PAGE["Defer and resume with changed and unchecked entries"]
    WAIT_PAGE --> PAGES
    CHECK_PAGE -->|No match, more entries| CHECK_PAGE
    CHECK_PAGE -->|Already covered| NO_TASK_EDIT
    CHECK_PAGE -->|One eligible edit or all pages clear| TASK_CHECK
    CHECK_PAGE -->|Protected example, conflict or incomplete check| PREVIEW
    COVERAGE -->|Linked| LINKED["Verify source grant, patch and independent review"]
    LINKED -->|Proposal| PREVIEW
    LINKED -->|Explicit write grant and all checks| RECHECK
    REFLECT -->|Transient runner or connection error| BACKOFF["Recheck consent and budget before up to two retries"]
    REFLECT -->|Codex login missing before launch| AUTHWAIT["Report authorization_required without charging a model attempt"]
    AUTHWAIT -->|After-turn| AUTHQUEUE["Keep the early task pending"]
    AUTHWAIT -->|Scheduled with retries| AUTHBATCH["Keep the same item and recheck approval after 15 minutes and idle time"]
    AUTHWAIT -->|Scheduled without retries| AUTHCADENCE["Keep the normal schedule"]
    AUTHWAIT -->|Next eligible check| RECHECK
    BACKOFF --> REFLECT
    TIMER --> AUDIT["Periodic version review and Curator"]
    AUDIT --> REUSE["Check reuse, first-pass outcomes and regressions"]
    REUSE -->|New evidence| QUEUE
    REUSE -->|Protected regression| MAINTAIN["Recheck approval, hashes and pins before rollback"]
    MAINTAIN -->|Automatic rollback| RECEIPT["Save the audit receipt with the restored candidate"]
    RECEIPT -->|Resume after interruption| MATCH{"Same audit, publication and intact unpinned predecessor?"}
    MATCH -->|Yes| ROLLED_BACK_REPORT["Finish the report and missing journal entry once"]
    MATCH -->|No| ROLLBACK_CHECK["Preserve the current skill for owner review"]
    RECEIPT -->|Normal completion| ROLLED_BACK_REPORT
    AUDIT -->|Curator enabled| LIBRARY_CHECK{"Unused automatic publication, checked alternative, no open problem, grants and A/B enabled?"}
    LIBRARY_CHECK -->|No| LIBRARY_REPORT["Report coverage, conflict or recommendation"]
    LIBRARY_CHECK -->|Yes| MERGE["Compare both roles on approved training inputs at least three times"]
    MERGE -->|Complete training loss| ALT["Consider one independent alternate replacement"]
    MERGE -->|Pass| HELD["Test quality and selection on both holdouts"]
    ALT -->|Training passes| HELD
    HELD -->|All checks pass| ARCHIVE["Recheck evidence, pins, archive protection and approval before reversible archival"]
    ARCHIVE -->|Moved| KEPT_CATALOG{"Native catalogs confirm the retained skill?"}
    KEPT_CATALOG -->|Yes| LIBRARY_REPORT
    KEPT_CATALOG -->|No| RETURN_SKILL["Return the original package if the source path is free"]
    CHOOSE -->|Personal| OWNER_CHECK
    COVERAGE -->|Personal skill| OWNER_CHECK{"Both scopes allow background work, current version, portable rule and independent project approval?"}
    OWNER_CHECK -->|No| PREVIEW
    OWNER_CHECK -->|Yes| HANDOFF["Release the project lock and wait for Home if busy"]
    PROJECT_TIMER["Approved project timer after verified return"] --> WAITING_HOME{"Home receipt missing or awaiting timer?"}
    WAITING_HOME -->|Yes, after idle and retry checks| HANDOFF
    WAITING_HOME -->|No| HOME_KEEP
    PROJECT_TIMER -->|Pending correction with current grants| OWNER_RETRY["Project worker rechecks the Home correction and delivers it once"]
    HANDOFF --> HOME_GRANTS{"Project and Home still approved before reading and saving?"}
    HOME_GRANTS -->|No| HOME_RETRY["Roll back unfinished intake. Recheck on a later approved project wake"]
    HOME_GRANTS -->|Yes| HOME_RECEIPT{"Existing manual receipt or review decision?"}
    HOME_RECEIPT -->|Yes| HOME_KEEP["Keep the owner's decision"]
    HOME_RECEIPT -->|No| HOME_TASK_ROUTE{"Current evidence, route and skill version?"}
    HOME_TASK_ROUTE -->|No| HOME_REVIEW["Keep the rule for manual review"]
    HOME_TASK_ROUTE -->|Yes| HOME_INTAKE["Reserve one observation and queue entry for this transfer"]
    HOME_INTAKE -->|Timer confirmed under current approvals| HOME_TASK["Home assesses a separate inferred lesson and rechecks its evidence"]
    HOME_INTAKE -->|Timer unavailable| HOME_PENDING["Keep unfinished entries for a later approved project wake"]
    HOME_INTAKE -->|Timer disabled| HOME_DIRECT["Service a due regular pass first, then handle each transfer under the same lock"]
    HOME_DIRECT -->|Deferred| HOME_PENDING
    HOME_DIRECT -->|Eligible| HOME_TASK
    HOME_PENDING -->|Project scheduler active| WAITING_HOME
    HOME_PENDING -->|Next eligible project wake| HOME_GRANTS
    HOME_TASK -.->|Every automatic submission| BG_CHECK
    HOME_TASK --> PREFLIGHT
    COVERAGE -->|Inferred from ordinary tasks| TASK_CHECK{"Two independent matching checks, or an examined result or recomputed transformation for SKILL.md only?"}
    TASK_CHECK -->|No| TASK_PRIVATE["Keep the draft private. An insufficient verdict cannot trigger quote repair"]
    TASK_CHECK -->|Yes| DRAFT
    COVERAGE -->|Other supported change| DRAFT["Prepare a private draft"]
    DRAFT -->|New skill| NEW_YAML{"Can local formatting preserve the name, description and body?"}
    NEW_YAML -->|No| PREVIEW
    NEW_YAML -->|Yes| PREFLIGHT
    DRAFT -->|Revision| PREFLIGHT{"Standard format, writable in-scope target, no collision, intact snapshot, current source hash?"}
    PREFLIGHT -->|No| PREVIEW["Preview the reason with zero evaluation calls"]
    PREFLIGHT -->|Yes| MODE{"ab_before_apply false?"}
    MODE -->|Yes| QUALIFY{"Lesson evidence, editable scope, and no blocking exception?"}
    MODE -->|No| COMPARE{"Automatic comparison permitted?"}
    COMPARE -->|No| LATER
    COMPARE -->|Yes| FOCUSED{"Focused review?"}
    FOCUSED -->|Yes| LATER["Keep the draft for scheduled A/B or verify-now"]
    FOCUSED -->|No| INDEP["Require approved independent cases and configured natural selection"]
    QUALIFY -->|Yes, new skill with scripts| BUNDLE{"Learning policy, script syntax, template bytes, and independent package review pass?"}
    BUNDLE -->|Yes| CHECKS
    BUNDLE -->|No| PREVIEW
    QUALIFY -->|Yes, text| CHECKS["Check lesson evidence and precise teaching details"]
    QUALIFY -->|No| PREVIEW2["Preview; record missing evidence or required A/B"]
    CHECKS -->|Pass and auto_apply and publication allowed| RELATED{"Related correction pending or unresolved contradiction?"}
    CHECKS -->|Fail or auto_apply false| PREVIEW
    RELATED -->|Yes| PREVIEW2
    RELATED -->|No, exact owner text| RECHECK["Recheck approved policy and current hashes"]
    RELATED -->|No, inferred task procedure| PRESERVE
    INDEP --> AB["Run A/B and selection checks on the same frozen snapshot"]
    AB -->|Pass and auto_apply true| EXISTING{"Revises an existing skill?"}
    AB -->|Fail or auto_apply false| PREVIEW
    EXISTING -->|Yes| PRESERVE{"Independent preservation review passes?"}
    EXISTING -->|No| RECHECK
    PRESERVE -->|Approved for exact source, candidate, and policy| RECHECK
    PRESERVE -->|Missing or rejected| PREVIEW
    RECHECK -->|Match| PINNED{"Is this revision target pinned in Curator?"}
    PINNED -->|Yes| PREVIEW
    PINNED -->|No or new package| NATIVE["Write exact native catalog path and verify path and content hash"]
    RECHECK -->|Mismatch| PREVIEW
    NATIVE -->|Match; A/B skipped| CHECKED["Record applied_checked"]
    NATIVE -->|Match; A/B passed| VERIFIED["Record verified publication"]
    NATIVE -->|Mismatch| RESTORE["Restore prior content from rollback data"]
    NATIVE -->|Interrupted| RECOVER["Recheck the saved intent, review and hashes before retrying a write"]
    RECOVER --> PINNED
    ANY -->|Ordinary creation| AUTHOR_CHECK{"Do the source turns or author input overlap an existing holdout?"}
    AUTHOR_CHECK -->|Yes| WAIT_CREATION["Keep the evidence and wait for independent checks without calling the author"]
    AUTHOR_CHECK -->|No or no holdout yet| ORDINARY["Draft from approved training evidence"]
    ANY -->|Ordinary revision| ORDINARY
    ORDINARY -->|Revision changes scripts| SCRIPT["Stage and check eligibility for static script publication"]
    ORDINARY -->|Eligible text draft| POLICY{"Scheduled A/B enabled?"}
    POLICY -->|No| MANUAL["Save the draft for explicit verification"]
    POLICY -->|Yes| INDEP
```

Fresh completed turns and accepted evaluations check the deadline. The worker
checks the persisted due time again after locking. `work` checks it on request.
A due batch takes precedence and an early attempt keeps the next batch date.

Unverified chat use stays diagnostic. Feedback on `without_skill` is attached
to the A/B run without rating the skill or triggering a revision by itself.
Learning's own A/B runs do not feed back into the journal.

```mermaid
flowchart TD
    A["Process a queued check"] --> B{"Reproducible defect and approved training inputs?"}
    B -->|No| C["Retain the evidence and skip generation"]
    B -->|Yes| D["Generate a candidate in an isolated snapshot"]
    D -->|Scheduled script revision| SCRIPT["Stage and check eligibility for static script publication"]
    D -->|Otherwise| E{"Approved checks and controlled A/B pass?"}
    E -->|No| F["Record the outcome without applying"]
    E -->|Yes| G{"Auto-apply enabled for a writable local text revision?"}
    G -->|No| H["Keep the qualified candidate for review"]
    G -->|Yes| PRESERVE{"Independent preservation review passes?"}
    PRESERVE -->|Missing or rejected| F
    PRESERVE -->|Approved| I["Recheck review, source, approval, and snapshot hashes before writing"]
    I -->|Match| K{"Scheduled publication?"}
    K -->|No| J["Apply atomically and retain rollback data"]
    K -->|Yes| N["Apply and probe the native catalog"]
    N -->|Match| Q["Record active hash and rollback history"]
    N -->|Mismatch| R["Restore the previous version"]
    I -->|Mismatch| F
```

The following step applies to scheduled creation and text revision with session
checks. Owner-supplied datasets keep their approved selection prompts.

```mermaid
flowchart TD
    FILE["Confirmed session file check"] --> HINT["Keep local evidence and any recognized operation"]
    HINT --> POLICY{"Comparison permitted and independent holdout available?"}
    POLICY -->|No| KEEP["No generated comparison"]
    POLICY -->|Yes| MATCH{"Unambiguous supported operation and no supplied negatives? For sorting, date alone is the key"}
    MATCH -->|No| USUAL["Keep existing checks"]
    MATCH -->|Yes| PAIR["Prepare fictional direct and nearby requests in the source group"]
    PAIR --> QUALITY{"Independent quality checks pass?"}
    QUALITY -->|No| STOP["No automatic publication"]
    QUALITY -->|Yes| LOAD["Require both positives to load and the nearby request to stay inactive"]
    LOAD -->|Failure or incomplete| STOP
    LOAD -->|Pass| NEXT["Continue ordinary publication checks"]
```

One reproducible defect can queue a revision. In `selection: all`, discovered
skills are observational for ordinary per-skill revisions until approved
datasets, fixtures, complete harness settings, and current approval are present.
Scheduled creation can use approved deterministic cases and save a draft before
an independent holdout exists. The automatic enrollment preset sets
`ab_before_apply: false`. Ordinary background Reflect reviews completed
journal tasks without pre-approved topic train/holdout cases. It checks
existing coverage, skips one-off observations, duplicates, and unresolved
lessons with reasons, and clarifies or creates lessons supported by independent
results. A single directly examined result or recomputed transformation
can support a narrow local SKILL.md change. Explicit corrections retain their
own publication rules. With the applicable automation and `auto_apply`
enabled, eligible lessons use the shared apply path without separate topic
approval. A named `unittest` failure and pass can support a private draft.
Sources and versions are retained. Benefit remains unmeasured until a later
independent A/B. Verified-repair hypotheses retain the separate
`experience_auto_apply` approval and require reproducible independent holdout
gain, protected-case checks, and natural-selection checks with `ab_before_apply: true`.
Automatic A/B stages, including audit, post-publication review, selection,
description and Curator consolidation, require that flag. A
[blind comparison on a later task](continuous-outcomes.md#blind-comparisons)
also requires separate approval. Its
[choice report](continuous-outcomes.md#choosing-an-outcome) uses complete
trials without triggering another run or a change to the installation.
When required A/B is
disabled, candidates remain drafts. Ordinary drafts remain
available for explicit verification with zero automatic A/B calls. A focused
review in strict mode keeps a
draft for scheduled or explicit evaluation. Revisions with existing protected
behavior cases stay in preview until an explicit A/B request. Before
any A/B dispatch, the common preflight checks standard format, an in-scope
writable target, name collisions, snapshot integrity, and the current
version/source hash. Failure reports a preview reason and makes zero evaluation
calls. The no-A/B path additionally checks that the snapshot exactly matches
the owner instruction, that revisions add it to the bound version, and that
the candidate preserves the required details, valid file shape, metadata and
mode preservation, current policy and source hashes, and the native catalog
path/hash. Failure restores the prior content atomically. If the A/B flag
is absent, implicit local discovery uses the automatic preset's A/B default
of `false`. A policy with a specified selection mode or legacy source list
keeps mandatory A/B when the flag is absent.
Strict A/B uses approved independent cases and configured natural-selection
checks on the same frozen candidate snapshot, then rechecks policy and hashes
before publication. The optimizer sees approved training evidence only. A/B
validation withholds the independent holdout and protects
previously confirmed behavior across configured runtimes. Explicit apply of
executable changes requires owner-provided tests in the configured offline
validation environment. Eligible Learning script drafts can publish after
static checks and independent review of the diff. Policies requiring A/B also
compare the snapshots as text without executing their scripts. Scheduled
auto-publication additionally requires `auto_apply:
true`, a writable local source, unchanged approval and hashes, and a successful
native catalog check; a failed check rolls back the change. The ordinary
per-skill revision worker promotes atomically with recovery data but does not
run this scheduled catalog probe.

### Periodic review of publications

```mermaid
flowchart TD
    T["Completed turn or periodic-review-now"] --> D{"Periodic deadline due or forced?"}
    D -->|No| W["Keep the deadline"]
    D -->|Yes| CLAIM["Claim or resume the same review ID"]
    CLAIM --> CHECK{"Approval current during selection and resume?"}
    CHECK -->|No, automatic| PAUSE["Keep the deadline, prior result and finished items"]
    PAUSE -->|Next eligible wake| CLAIM
    CHECK -->|No, forced planning| ERROR["Report the approval error"]
    CHECK -->|Yes| INPUTS{"New selection or matching approval digest?"}
    INPUTS -->|Changed or missing digest| RECOVER["Record completed rollback or restore an unconfirmed swap if still authorized and unchanged"]
    RECOVER --> STALE["Keep finished work, flag conflicts for review, close as stale_inputs and select again next review"]
    INPUTS -->|Yes| P["Check publication periods from the first revision when selecting or resuming targets"]
    INPUTS -->|Eligible selection signal| INSTALLED{"Same review already exchanged the description?"}
    INSTALLED -->|No| VISIBLE{"Codex descriptions visible if required?"}
    INSTALLED -->|Yes| MATCH{"Current approval, recorded evidence and installed tree still match?"}
    MATCH -->|No| BLOCK
    MATCH -->|Yes| RECEIPT["Use the saved catalog result or finish the missing check"]
    RECEIPT -->|Confirmed| END
    RECEIPT -->|Failed| RESTORE["Restore the original if still owned by automation"]
    RESTORE --> BLOCK
    VISIBLE -->|Hidden or unknown| SKIP["Keep signal for a later review"]
    VISIBLE -->|Yes| PREP{"Approval and inputs available before the next read, copy or SQLite retry?"}
    PREP -->|No, automatic| PAUSE
    PREP -->|No, forced| BLOCK["Report the blocked item"]
    PREP -->|Ready, description| TRIGGER{"Repeated misses on training positives?"}
    TRIGGER -->|No| END
    TRIGGER -->|Yes| DESC["Optimize only the description with one training retry"]
    DESC -->|Training passes| CHOICE["Check new positives and close negatives on holdout"]
    CHOICE -->|Gain with no regression| QUALITY["Preserve approved quality checks when available"]
    QUALITY --> G
    P --> KIND{"Built-in review with A/B disabled?"}
    KIND -->|Yes| EVIDENCE["Check the live version, snapshot, and new evidence"]
    EVIDENCE --> QUEUE["Queue eligible corrections for Reflect and report zero A/B calls"]
    KIND -->|No| PREP
    PREP -->|Ready, quality| A["Compare active version, predecessor when available, and clean baseline"]
    A --> R["Record audit and per-harness reports"]
    R --> M{"Improve mode and eligible training evidence?"}
    M -->|No| END["Keep the report"]
    M -->|Yes| REUSE{"Same comparison, optimizer and reproduced problems?"}
    REUSE -->|Reuse saved proposal| O["Check the proposal for this exact version"]
    REUSE -->|New inputs or missing proposal| DRAFT["Optimize on approved training evidence"]
    DRAFT --> O
    O -->|No change| END
    O -->|Text candidate| H["Check withheld holdout and protected cases across targets"]
    O -->|Eligible script candidate| SC["Run static checks and any required text-only A/B"]
    SC --> PRESERVE
    H --> G{"Gain, auto-apply, and publication checks pass?"}
    G -->|No| END
    G -->|Yes| PRESERVE{"Independent preservation review passes?"}
    PRESERVE -->|Missing or rejected| END
    PRESERVE -->|Approved| PIN{"Is the exact source pinned?"}
    PIN -->|Yes| END
    PIN -->|No| PUB["Recheck approval and publish with native checks and rollback protection"]
```

The periodic deadline is separate from the ordinary batch and a forced review
preserves it. See [periodic review](learning.md#periodic-review) for scope,
configuration, and reports.

### From a conversation or verified evidence to publication

```mermaid
flowchart LR
    A["Explicit work or hook wake"] --> DUE{"Interval due or batch resuming?"}
    DUE -->|No| WAIT["Keep collecting; no scheduled batch calls"]
    DUE -->|Yes| B["Scan scoped evidence and artifact checks"]
    B -->|Verified experience and approved inputs| GEN["Prepare a candidate using existing Learning"]
    B -->|Reflect enabled and eligible chat signals| REF["Extract a reusable lesson and check skill coverage"]
    B -->|No eligible batch items| EMPTY["Skip drafting"]
    EMPTY -->|Scheduled worker only| OPTIONAL["Check separate permissions, evidence and budget for the benefit judge and follow-up comparisons"]
    OPTIONAL -->|Reuse and detection enabled| PROBLEM_HISTORY["Reconcile supported first-pass problems in the existing journal"]
    PROBLEM_HISTORY --> HISTORY_STATE["Keep the problem ID and record new evidence, withdrawal or version changes"]
    HISTORY_STATE --> SUPPORTED{"Confirmed problem and eligible Reflect material?"}
    SUPPORTED -->|No| WATCH_PROBLEM["Report missing evidence or retire unstarted work"]
    SUPPORTED -->|Yes| ONE_REPAIR["Bind one existing job and exclude matching optimizer receipts"]
    ONE_REPAIR --> CURRENT_REPAIR{"Current evidence, target, permission and attempt budget?"}
    CURRENT_REPAIR -->|Yes| REF
    CURRENT_REPAIR -->|No| WATCH_PROBLEM
    OPTIONAL -->|Approved follow-up trials| UNIQUE_TASK{"Independent of earlier completed requests and trials?"}
    UNIQUE_TASK -->|Yes| TRIAL["Compare in fresh sessions within the approved budget"]
    UNIQUE_TASK -->|Copy or unavailable| NO_TRIAL["Skip dispatch and retain existing results"]
    TRIAL --> MODEL_MATCH{"Each Hermes call identified and solver arms matched?"}
    MODEL_MATCH -->|No| MODEL_STOP["Stop the trial and retain charges"]
    MODEL_MATCH -->|Yes or another client| PAIRS["Report pairs and costs by solver and grader protocol"]
    MODEL_STOP --> PAIRS
    NO_TRIAL --> PAIRS
    PAIRS --> COMPLETE{"Independent inputs, current publication, confirmed protocols, complete trials and consistent wins across groups?"}
    COMPLETE -->|Yes, no observed veto| FOLLOWUP_CHOICE["Report the winning variant for forced use only"]
    COMPLETE -->|No or observed veto| FOLLOWUP_ABSTAIN["Report why the comparison cannot choose"]
    REF -->|Suitable target or uncovered task| ST["Stage a private draft"]
    ST -->|Bound repair| REPAIR_CHECK["Recheck exact inputs and source again before approved publication"]
    REPAIR_CHECK -->|Check the replacement or resume the exchange| REPAIR_CONFIRM{"Catalog confirms the successor and original evidence holds without new conflicts?"}
    REPAIR_CONFIRM -->|No| REPAIR_RESTORE["Restore the original if still owned or request review"]
    REPAIR_CONFIRM -->|Yes| WAIT_USE["Wait for independent checked use in the same family, client and profile"]
    WAIT_USE -->|First pass, no later correction| REPAIR_PROOF{"Did the check cover the original defect?"}
    REPAIR_PROOF -->|Yes| OBSERVED_REPAIR["Record observed reuse separately from measured benefit"]
    REPAIR_PROOF -->|No| NEED_PROOF["Keep the task result and explain the missing repair check"]
    NEED_PROOF --> WAIT_USE
    WAIT_USE -->|New defect| RETURNED_REPAIR["Link recurrence and check the existing confirmation rule and budget"]
    OBSERVED_REPAIR -->|Late correction| RETURNED_REPAIR
    RETURNED_REPAIR --> SUPPORTED
    WAIT_USE -->|Snapshot replaced| OLD_REPAIR["Retain the publication link and stop crediting new results"]
    HISTORY_STATE -.->|Read only| REPAIR_VIEW["Show the original and current versions, job, decision and unmet requirements in status and periodic review"]
    WAIT_USE -.->|Verified publication and independent results| REPAIR_VIEW
    REF -->|Ambiguous, read-only, or one-off| P["Record the review outcome in preview"]
    ST -->|Owner-approved experience hypothesis| H
    M["Explicit request in the current chat"] -->|Relevant turns, no waiting period| ST
    ST -->|Scheduled candidate or verify-now| PF{"Common preflight passes?"}
    GEN -->|Revision changes scripts| SCRIPT{"Approved static script publication?"}
    ST -->|Revision changes scripts| SCRIPT
    SCRIPT -->|Yes| STATIC["Run static checks, any required text-only A/B, and independent diff review"]
    STATIC -->|Pass| RECHECK
    STATIC -->|Fail| RPT
    SCRIPT -->|No| RPT
    GEN -->|Eligible text draft| PF
    PF -->|No| PFF["Preview failure reason; zero evaluation calls"]
    PF -->|Yes| REQUEST{"Explicit A/B requested?"}
    REQUEST -->|Yes| H
    REQUEST -->|No| POLICY{"ab_before_apply false?"}
    POLICY -->|Yes| QUALIFY{"Verbatim owner rule and no protected cases?"}
    POLICY -->|No| H{"Approved independent cases available?"}
    QUALIFY -->|Yes| TEXT["Check precise teaching details and text-only restriction"]
    TEXT -->|Exact owner text and auto_apply true| RECHECK["Recheck approved policy and hashes"]
    TEXT -->|Fail or auto_apply false| RPT["Keep the candidate in preview"]
    QUALIFY -->|No| EXPLICIT["Preview; require explicit A/B"]
    H -->|No| W["Keep the draft and await checks"]
    W -->|Approve cases and resume| H
    H -->|Yes| E["Run A/B and configured natural selection on the same snapshot"]
    ST -->|Explicit apply, A/B optional| MA["Publish by owner action"]
    E -->|Explicit apply after report| MA
    E --> G{"Quality, configured trigger checks, and auto_apply pass?"}
    G -->|No| RPT["Keep the candidate and report"]
    G -->|Yes| EXISTING{"Revises an existing skill?"}
    EXISTING -->|Yes| PRESERVE{"Independent preservation review passes?"}
    EXISTING -->|No| RECHECK
    PRESERVE -->|Approved for exact source, candidate, and policy| RECHECK
    PRESERVE -->|Missing or rejected| RPT
    RECHECK -->|Match| AC["Write exact native path and verify path and content hash"]
    RECHECK -->|Mismatch| RPT
    AC -->|Exact version discovered| Q["Record active hash and rollback history"]
    AC -->|Native check fails| V["Restore previous version or remove the new skill"]
    Q --> RB["Rollback checks the active hash"]
    MA --> RB
```

Manual `apply` reports `applied_manual_unverified` when the owner publishes a
draft without a passing verification. Scheduled auto-apply requires a passing
evaluation and rechecks approval, hashes, and the native catalog. A revision
from the existing Learning worker may need to be staged with `--source` to get
an ID for manual verification or apply. Reflected drafts already have an ID.

Curator operations are separate from Learning publication: `curate` reports
local skills, duplicate signals, pins, and archive protection and eligibility. Use `pin` and
`unpin` to control automatic revisions, regression rollback and archival for a local
source. `archive` requires an explicit command and
an unpinned, non-symlinked skill created and applied by SkillCraft in a
supported local skill root. `restore` names the resulting archive ID.
