# macOS scheduler acceptance for #70

This manual protocol checks the installed user LaunchAgent, a real sleep and wake, a restart and GUI login, and the idle timer after removal. Run it on a disposable macOS host or VM as a dedicated temporary GUI user. Use a fresh account with no model credentials, harness sessions, SkillCraft registrations, or other SkillCraft scheduler job. Keep the fixture and the evidence under that account's home so they survive a restart.

Obtain explicit approval for each sleep, restart, logout, and login before carrying it out. Use the macOS UI for those transitions. The commands below prepare the fixture and record observations. Do not run any of the install, transition, or removal steps on an everyday account.

The fixture uses a synthetic interrupted Learning batch with zero items. A successful worker finishes that exact batch without calling a model or publishing a skill. Use the publication acceptance check at the end if claiming that an eligible proposal was published exactly once.

On installation, inspect the plist with `plutil -p "$PLIST"`. Its program arguments must invoke the standalone verifier with isolated Python, the versioned snapshot entry point and `scheduler-tick`. Record the digest names for the verifier and snapshot. Check that the job exits successfully after login and that the expected journal row changes.

## Optional agent lifecycle

Use the disposable account described below and start with no existing
SkillCraft job. Do not exercise first-run behavior from the main account
or share the installation record between tests. No provider login is
necessary for these checks.

1. Start two installed clients concurrently. Confirm a single SkillCraft
   dialog. Choose standard mode and restart both clients. Expect no second
   dialog, plist or loaded job. Leave project permissions unchanged.
2. In a fresh test account, choose autonomous mode. Confirm that
   `scheduler-agent status` shows `installed` and `active`, then confirm
   a successful check under the actual launchd label. Repeat the launch
   and confirm the same runtime and no dialog.
3. Change the installed test plugin through its native update path. Open a
   fresh session. Verify the runtime digest changed, the verifier matches,
   and the first check completed. Starting an older pinned sibling must
   preserve the new runtime. Test an invalid update separately and confirm
   the last verified job remains available.
   For Codex, record the installed Marketplace version and hook trust
   before and after the update. Check an existing conversation, a fresh
   session and a resume after restart. Send the first message and correlate
   the `SessionStart` completion with the lifecycle process. Check status
   from the new package before activation and after a successful refresh.
   Run both client orders with and without matching OpenCode runner inputs.
   Verify `opencode.available`, the pending queue and a single eligible tick.
   Keep the timer and its approved client profiles isolated throughout.
4. With the synthetic batch below and the standby timer active, unload
   only the disposable job using `launchctl bootout "$DOMAIN/$LABEL"`.
   Leave the plist intact. Do not invoke a tick, arm a timer or open a
   new chat. Require one warning and a single completed batch after idle.
   Run `scheduler-agent install` and check for successful handover.
5. Remove one of two plugins. Keep the other installed across two checks
   and expect no prompt. Remove the last plugin. Test OpenCode with the
   package cache still present. After two checks accept removal and confirm
   that the job and plist are gone and that the journals are intact. Repeat
   in fresh fixtures with a decline and a reinstall while the dialog is open.
   Both must preserve the job.

## A native turn between two Reflect requests

Run the offline control from the repository root with the development
interpreter. It uses synthetic user and assistant events for both routes.

```sh
python3 -B -m unittest tests.test_learning_dispatch.ReflectDispatchTests
```

For native acceptance, run the [Reflect fixture](reflect_turn.py) separately
from sleep and login. It starts the installed worker with its inherited
lock, seeds two unrelated tasks and holds the first local response after
dispatch grants admission. It uses the profile worker for Hermes. The
foreground prompt must come from the client itself.

| `CLIENT` | Native start | Native success |
| --- | --- | --- |
| `opencode` V2 | `session.inbox.enqueued` | `session.execution.succeeded` |
| `hermes` one-shot chat with `--format stream-json` | `system` with subtype `init` | `result` with exit code zero |
| `cli` Codex with `exec --json` | `turn.started` | `turn.completed` |
| `desktop` local Codex app server | `turn/start` | `turn/completed` |

For each client and each `PAIRING` (`same` and `independent`), use a fresh
private `ROOT` under `/private/tmp`. Put the disposable `HOME`, project
(`PROJECT`) and installed skill (`SKILL`) under it. Use only loopback, no
credentials, synthetic inputs and a local foreground server that can pause
before replying. Record the client, Python and plugin versions and confirm
registration. Start the client and fixture from a clean environment
(`env -i`) with a trusted `PATH`. Set `HOME`, `TMPDIR`, `CODEX_HOME` and
`XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`
under `ROOT`. Do not inherit external configuration or plugin paths.

Enable project Learning with session capture, background work, Reflect and
creation. Disable the timer, after-turn work, periodic review, semantic
grouping, curator, comparison, A/B, automatic application and publication.
For Hermes, use an auto-importing profile under the test home, set
`HERMES_HOME` and enable the profile too. Start with an empty journal.
Name the foreground provider `fixture` (`custom` for Hermes). Select the same
provider for the background model in the shared case and `independent` in
the control. For Codex the fixture passes the corresponding provider digest
at admission. Leave the client on the same foreground provider throughout.

```sh
mkdir -m 700 "$ROOT/signals"
python3 -IB tests/reflect_turn.py "$SKILL" "$PROJECT" "$ROOT/signals" "$CLIENT" "$PAIRING"
```

In a second terminal, inspect the files in `$ROOT/signals`. Limit each
wait to 120 seconds, including waits for dispatch and client events.
On timeout, release the local response, stop the test client and fixture
and record the case as incomplete.

1. After `sent1.json`, send a tool-free native prompt. Hold the foreground
   response until step 3. In the journal under the state in `where.json`,
   join `request_starts`, `messages` and `request_routes` on `seq`. Require
   one open user turn for that session. Compare `request_routes.resource`
   with `provider` in `where.json`. Both tags (`provider`, `bg`) must be known
   and equal only for `same`. Hermes may supply the session ID only at exit.
2. Run `touch "$ROOT/signals/return-first"`. Save the first response hash.
   - **Shared provider.** Wait for `foreground_active.json`. The fixture
     observes `Worker.report` because scheduler status omits timerless
     waits. Require one saved lesson, one completed `run.json` and no
     `sent2.json`. The two Reflect items must be done and running.
   - **Independent provider.** Require `sent2.json`, `settled.json` and
     two lessons before releasing the prompt.
3. Release the foreground response. Wait for native success and a matching
   assistant message by harness, session and turn before stopping the
   client. Either can arrive first. For the shared provider also require
   `resumed.json`. In `sent2.json`, expect `active` and `matched_terminal`
   to be 0 and 1 for the shared provider, 1 and 0 for the independent one.
4. After `settled.json`, verify two distinct submissions with matching
   run receipts and lessons, an unchanged first response, no publication
   and no after-turn charges. The batch resource summary must show two
   `runner_attempts`, two `model_runs`, zero `failed_runs` and zero
   `unknown_outcomes`. Run `touch "$ROOT/signals/recheck"`. Require
   `idle.json` with `not_due` and no further submissions. Report the event
   order and counts for all eight cases and list setup failures separately.

## Matched queue comparison

Use [the offline planner](queue_comparison.py) from the repository root.
It generates synthetic inputs, orders trials and summarizes observations.
It makes no model calls. The [unit tests](test_queue_comparison.py) replay
known counts, delays, missing evidence and a failed job without a client.

```sh
python3 -B -m unittest tests.test_queue_comparison
python3 -IB tests/queue_comparison.py --fixtures
python3 -IB tests/queue_comparison.py --blocks 5
```

Compare the local control and a provider in **separate runs**. First
freeze the plugin and client versions, provider, model, effort, input
set, checks and stopping rule. Keep one shared route for both projects.
For a remote run get explicit approval for that provider, the synthetic
inputs including background data, and a spending limit. Enforce it before
each dispatch including retries. Stop if the next dispatch could exceed
the limit or if the billing route is uncertain. Leave remote results
inconclusive without permission or sufficient observations.

One block schedules 15 foreground turns and 27 background jobs. Five
blocks balance positions within each case. Ten also balance adjacent
mode pairs. A single block is a pilot. These counts exclude retries and
extra calls such as tool follow-ups. Never treat them as billing limits.

Use the clean profiles described [above](#a-native-turn-between-two-reflect-requests).
Enable foreground capture only. Use a separate disposable background
project for each trial, text-only workers and synthetic evidence.
Disable automatic wakeups, comparison, A/B, curator, grouping, automatic
application and publication. Isolate the observation from other workers.

| Mode | Work at foreground dispatch |
| --- | --- |
| `empty` | None |
| `pending` | Three distinct queued Reflect tasks |
| `reflect` | One running Reflect |
| `improve` | One running Improve optimizer on a synthetic correction |
| `reflect_queue` | One running Reflect and three more queued |

1. For the local control use a loopback responder with one slot. Return
   a skip for Reflect after 3.05 s and no change for Improve after 3.15 s.
   Stream the reference one line at a time starting at 60 ms with 16 ms
   between lines. Keep synthetic usage counts separate from provider use.
2. Follow the generated order. In active modes wait for the background
   request to start. Verify the journal state at dispatch. Start a fresh
   native turn with only the case's `prompt`. For `tool`, allow just one
   read-only lookup of the fixed test record returning `QF82. Total 12.`
   Check the answer against `reference` after trimming outer whitespace.
   Record client overlap separately from any evidence of server overlap.
3. After the turn, let the worker finish and run pending jobs in order.
   Match each original ID to its batch, completed item, successful model
   result, usage and timing. Require one completion per job. Check that
   another wake reports `not_due`. This measures controlled draining.
   Test unattended resumption separately.
4. Save the schedule fields plus `source` (`local` or `provider`), fixed
   private `provider` and `model` labels, `foreground` and `jobs` in one
   JSON object per line. See [sample](test_queue_comparison.py) for the
   field names. Record unknown numeric values as `null`. Keep failed
   turns and charges. Leave absent trials out without reordering others.
   A missing receipt leaves the full sum unknown. `partial` gives the
   known subtotal and its count of individual receipts, including those
   from failed turns. A subtotal cannot establish remaining budget.

Use a monotonic clock. For `foreground`, measure from dispatch to first
nonblank text and terminal event. Count output tokens per second over
the whole turn, including tool time. Set `overlap` only if a background
request was in flight at dispatch. In `jobs`, use trial-local integer
IDs, `running` or `pending` at dispatch, and `reflect` or `improve`.
Measure each `wait_ms` from its own enqueue to start and `elapsed_ms`
from the **first** enqueue to that job's confirmed completion. Report
the median wait within each trial and time until all its jobs finish.

```sh
python3 -IB tests/queue_comparison.py --blocks 5 --observations "$RUN/observations.jsonl"
```

Keep the JSON report private. Publish only aggregates across multiple
trials. For a pilot or a single observation publish counts of trials only.
Pair each verified turn with the empty control
in its block and case. Report counts and missing rows alongside each
metric's sample size. With five independent blocks the sample range
covers the population median with nominal probability 93.75%. With ten
the second through ninth values give 97.85%. Shared load can correlate
blocks. The nearest-rank p95 is the maximum at both sizes. A complete
measurement alone cannot establish a general slowdown or token savings.

## Provider-backed checks

Run these checks separately from the empty-batch fixture. Use disposable
profiles and a distinct project and journal for each client. Keep the
private evidence on a volume that survives a restart. Multiple projects
can share a scheduled pass. Record a separate result for each project.

1. Enable capture and background work with comparison and publication
   disabled. Install the same revision in Codex CLI, local Codex in Desktop, OpenCode
   V2 and Hermes. Verify hooks. Track the Hermes profile and shared journal
   separately.
2. Use one tool iteration for the after-turn trigger. Hold the
   disposable journal's worker lock before collecting a new turn and stop
   only its idle timer, or hold the timer lock to simulate timer loss.
   Record which method was used. Run a synthetic file read through each
   native client. Check the actual model result and paired message IDs.
   Save the pending task ID, last message
   sequence, activity time, deadline, budget, policy hash and draft count.
3. Before installing the job, check the [runner prerequisites](../plugins/skillcraft/skills/skillcraft/references/learning.md#resuming-after-login).
   Verify that the OpenCode bundle and recorded Node path are in the private
   runtime and that service discovery works with the job's HOME and PATH.
   Confirm the Hermes executable resolves and its enrolled profile has a
   valid provider login. Check the Desktop app server uses the test profile.
4. Release the locks before the first eligible check. Run the sleep and
   restart phases below with fresh turns and separate approval for each
   transition. After wake or GUI login, leave the clients idle. Do not send
   another message or invoke a manual tick. Record the first eligible check,
   worker start, provider outcome and matching draft or reason for omission.
   A closed queue row alone does not establish a successful model call.
5. Observe two more passes. Require one terminal result per original task,
   no duplicate task in the shared Hermes journal and no comparison or
   publication. Report any delayed service startup or login failure
   separately. Remove only the test services, sign out disposable profiles
   and verify journal integrity. Retain sanitized counts and timings.

### A deadline inside real sleep

For [#79](https://github.com/pnpwin/skillcraft/issues/79) use the four
provider-backed queues above. A task already eligible at sleep entry
only tests recovery of overdue work. The separate restart and login
check has its own queue IDs and revision.

1. Use one pending task per client. Complete any initial empty scheduled
   scan before the turn. Match the task to its journal, witness, source
   turn and message sequence. Save the activity time, attempt count,
   available budget and the last pre-sleep decision for each queue.
   Release the test locks. Require a stable activity clock and no new
   foreground work.
2. With no other work due and budget available, the effective deadline
   is the latest of the activity time plus `idle_minutes`, the scheduler
   retry time and any pending login retry. Check it against the recorded
   `next_due_at` before sleep. Allow time to enter sleep before the
   earliest deadline and to stay asleep past the latest one.
3. Keep the UTC offsets and precision of the power events. Verify the
   same boot and a single sleep interval containing **all four**
   deadlines strictly inside it. Use the first actual wake, including
   DarkWake. Ignore wake requests. A missed deadline, overlapping
   timestamp uncertainty or missing event leaves this case inconclusive.
4. Record every automatic pass from before sleep through two more passes
   after completion, including any targeted retry. Match each start to
   the first eligible pass with capacity. Account for earlier deferrals
   with the actual provider limit and competing workers. Check the
   child's decision, original queue ID, batch, item, attempt and final
   receipt. Report skipped proposals and incomplete calls separately.
   A closed task or the latest scheduler status alone cannot prove this.
5. Check unchanged messages and policies, journal integrity and removal
   of the test services and registrations. Keep IDs, paths and raw logs
   private. Share elapsed times and aggregate counts only.

The [scheduler test](test_learning_scheduler.py) skips over idle and retry
deadlines on a simulated clock. It exercises capacity and repeated checks
with a mock worker. Physical sleep still requires the approved window.

## Set up the test account

Use Bash for the commands. Set `CHECKOUT` to an absolute path to the exact SkillCraft revision or candidate checkout, and `TEST_PYTHON` to an absolute path to a trusted Python 3.14.0 or newer. Copy the skill into the disposable account. Keep the copy private and leave all production installations untouched.

```bash
umask 077
set -o pipefail
RUN="$HOME/skillcraft-scheduler-test"
mkdir "$RUN"
cp -R "$CHECKOUT/plugins/skillcraft/skills/skillcraft" "$RUN/skillcraft"
git -C "$CHECKOUT" rev-parse HEAD > "$RUN/checkout.txt"
git -C "$CHECKOUT" status --porcelain >> "$RUN/checkout.txt"
tar -cf - -C "$RUN" skillcraft | shasum -a 256 > "$RUN/source-archive.sha256"
printf 'export TEST_PYTHON=%q\n' "$TEST_PYTHON" > "$RUN/session.sh"
cat >> "$RUN/session.sh" <<'ENV'
umask 077
set -o pipefail
export RUN="$HOME/skillcraft-scheduler-test"
export SKILL="$RUN/skillcraft"
export PROJECT="$RUN/project"
export LABEL="org.skillcraft.learning.scheduler"
export DOMAIN="gui/$(id -u)"
export PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
sc() { "$TEST_PYTHON" -B "$SKILL/scripts/learning.py" "$@"; }
ENV
. "$RUN/session.sh"

sw_vers > "$RUN/os.txt"
uname -m >> "$RUN/os.txt"
"$TEST_PYTHON" -VV > "$RUN/python.txt"
"/bin/launchctl" print "$DOMAIN" > /dev/null
test ! -e "$PLIST" && test ! -L "$PLIST"
test ! -e "$HOME/.local/share/skillcraft/scheduler/registry.json"
test ! -L "$HOME/.local/share/skillcraft/scheduler/registry.json"
"/bin/launchctl" print "$DOMAIN/$LABEL" > "$RUN/service-before.txt" 2>&1
```

The last command must fail because the service does not exist in the already verified GUI domain. Inspect the error. Stop if a service or plist exists, the GUI domain is inaccessible, or the account has previously used the scheduler. Keep the copied source archive hash alongside the commit ID and dirty status. Record the version and profile of any harness used in the test. The synthetic fixture needs no harness login.

```bash
mkdir -p "$PROJECT/.skillcraft"
git -C "$PROJECT" init -q
cat > "$PROJECT/.skillcraft/learning.json" <<'JSON'
{
  "schema_version": 1,
  "enabled": true,
  "scope": "project",
  "selection": "all",
  "sources": [],
  "automation": {
    "reflect": true,
    "create": true,
    "improve": false,
    "auto_apply": false,
    "ab_before_apply": false,
    "interval_days": 365,
    "permissions": {
      "capture": false,
      "background": true,
      "comparison": false,
      "publication": false
    },
    "scheduler": {"enabled": true, "idle_minutes": 3, "drain_queue": true}
  }
}
JSON
sc enable "$PROJECT" > "$RUN/enrollment.json"
sc status "$PROJECT" > "$RUN/project-before.json"
sc scheduler-agent status > "$RUN/agent-before.json"
sc scheduler-tick --dry-run > "$RUN/tick-before.json"
shasum -a 256 "$PROJECT/.skillcraft/learning.json" > "$RUN/hashes.sha256"
```

Verify that the project scheduler is registered, background work is allowed, and the agent is absent. The registration can precede journal creation. Confirm that there is only one scope.

## Prepare a recoverable batch

Save the helper below as `$RUN/fixture.py`. It initializes the regular schedule well beyond this test and inserts a synthetic interrupted batch. Each phase deliberately gives that batch a new ID. The synthetic message gives the test a new idle window without opening a native chat. The helper also reads the journal and can re-arm the fallback using the same function called by the native completion path.

```python
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, os.environ["SKILL"])
from scripts import learning, learning_batch, learning_scheduler

config = learning.config_for(Path(os.environ["PROJECT"]))
assert config and learning_scheduler.policy(config), "Fixture policy is not approved"
assert config["learning_permissions"] == {
    "capture": False,
    "background": True,
    "comparison": False,
    "publication": False,
}
journal = config["state"] / "journal.sqlite"
action = sys.argv[1]
if action == "seed":
    phase = sys.argv[2]
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    with learning.connection(config) as db:
        learning_batch._ensure_schema(db)
        assert not db.execute("SELECT 1 FROM learning_batches WHERE status='running'").fetchone()
        db.execute(
            "INSERT OR REPLACE INTO learning_automation_schedule "
            "(id,next_due_at,last_started_at,updated_at) VALUES(1,?,?,?)",
            ((now + timedelta(days=365)).isoformat(), stamp, stamp),
        )
        db.execute(
            "INSERT INTO messages(harness,session,turn,role,bindings) "
            "VALUES('test','macos-scheduler',?,'assistant','{}')",
            (phase,),
        )
        cursor = db.execute(
            "INSERT INTO learning_batches(status,created_at,updated_at,schedule_kind) "
            "VALUES('running',?,?,'scheduled')",
            (stamp, stamp),
        )
        batch_id = cursor.lastrowid
    learning_scheduler._note_activity(config)
    print(json.dumps({"phase": phase, "batch_id": batch_id, "seeded_utc": stamp}))
elif action == "read":
    with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as db:
        print(json.dumps({
            "batches": db.execute(
                "SELECT id,status,created_at,updated_at FROM learning_batches ORDER BY id"
            ).fetchall(),
            "scheduled_items": db.execute("SELECT COUNT(*) FROM learning_batch_items").fetchone()[0],
            "integrity": db.execute("PRAGMA quick_check").fetchall(),
        }))
elif action == "arm":
    learning_scheduler.arm(config["root"], None)
else:
    raise SystemExit("Expected seed, read, or arm")
```

Record before and after each transition. Use a new capture name each time. The dry-run command reports eligibility and leaves the working state alone. Do not run `scheduler-tick` without `--dry-run` during the live phases, since a manual tick could produce the result attributed to launchd.

```bash
cat >> "$RUN/session.sh" <<'ENV'
fixture() { "$TEST_PYTHON" -B "$RUN/fixture.py" "$@"; }
capture() {
    local phase="$1"
    date -u '+%Y-%m-%dT%H:%M:%SZ' > "$RUN/$phase.time"
    sysctl -n kern.boottime > "$RUN/$phase.boot"
    stat -f '%Su' /dev/console > "$RUN/$phase.console"
    /bin/launchctl print "$DOMAIN/$LABEL" > "$RUN/$phase.service" 2>&1 || true
    sc scheduler-agent status > "$RUN/$phase.agent.json"
    sc status "$PROJECT" > "$RUN/$phase.project.json"
    fixture read > "$RUN/$phase.journal.json"
}
ENV
. "$RUN/session.sh"
fixture seed awake > "$RUN/awake.seed.json"
```

## Exercise the agent and the system transitions

Install only in the temporary user. Verify the printed service label, GUI domain, plist path, interval, and arguments. Read back the executable and snapshot paths. The snapshot path must be outside the copied source and the actual tick argument must be `scheduler-tick`.

```bash
sc scheduler-agent install | tee "$RUN/install.json"
/usr/bin/plutil -lint "$PLIST"
/usr/bin/plutil -p "$PLIST" > "$RUN/plist.txt"
shasum -a 256 "$PLIST" >> "$RUN/hashes.sha256"
"$TEST_PYTHON" -B - "$PLIST" >> "$RUN/hashes.sha256" <<'PY'
from hashlib import sha256
from pathlib import Path
import plistlib
import sys

job = plistlib.loads(Path(sys.argv[1]).read_bytes())
args = job["ProgramArguments"]
assert args[-6:-3] == ["-I", "-S", "-B"] and args[-1] == "scheduler-tick"
verifier, script = map(Path, args[-3:-1])
assert verifier.name == f"verify-{script.parents[1].name}.py"
assert verifier.read_bytes() == script.with_name("learning_launchagent.py").read_bytes()
for path in (verifier, script):
    print(sha256(path.read_bytes()).hexdigest(), path)
PY
capture awake-before
mv "$SKILL" "$RUN/displaced-skillcraft"
```

Once the idle deadline passes, wait for the next two 60-second checks and allow the local worker to finish. While the source is displaced, record the service state without using the CLI from that source. Restore the copied source, then capture the journal.

```bash
/bin/launchctl print "$DOMAIN/$LABEL" > "$RUN/displaced.service"
mv "$RUN/displaced-skillcraft" "$SKILL"
capture awake-after
```

Expect one loaded service, an increased launchd run counter, a later scheduler `last_check_at` and `last_completed_at`, and the same fixture batch ID with status `done` in the journal. Record the actual elapsed time and last exit status. Check that the job remains attached even when launchd shows no running process between ticks.

For real sleep and wake, seed a new batch with `fixture seed sleep > "$RUN/sleep.seed.json"` and run `capture sleep-before`. Enter sleep from the macOS UI before the three-minute deadline. Leave the host asleep past the recorded deadline, then wake it. Use the host's sleep and wake timestamps to verify the interval. After the next checks, record the journal and the matching power-management events.

```bash
/usr/bin/pmset -g log | awk '/Entering Sleep state|Wake from/ { print }' | tail -n 8 > "$RUN/sleep.events"
capture sleep-after
```

The boot time should be unchanged and the same pending batch should complete without a new chat. A batch that completed before sleep does not exercise recovery. Keep the sleep and wake timestamps local and publish only the relevant elapsed time.

For a real restart, seed `fixture seed restart > "$RUN/restart.seed.json"` and run `capture restart-before`. Restart from the macOS UI before the deadline. After the separately approved GUI login to the test account, source `"$HOME/skillcraft-scheduler-test/session.sh"` in Terminal. Leave the harnesses closed. Do not reinstall, kickstart the job, or run a manual tick. Run `capture restart-after` once the idle deadline and next checks have passed. Require a changed boot time, automatic loading of the same plist and snapshot, and completion of the same pending batch. For a logout and login on the same boot, repeat with a distinct `login` batch and require a verified logout plus a new GUI login while the boot time stays the same.

For each phase, compare the state again after two additional ticks. Require exactly one completion for the seeded batch ID, zero new batch rows, zero scheduled items, and a clean journal integrity result. Correlate IDs and UTC times against launchd and the scheduler. A new launchd run or a preview result alone cannot show that work completed.

## Remove and verify the fallback

Complete the active test batch before removal. Save the registry record and journal row summary. Run the normal remove command, confirm that the plist and GUI service are absent, and compare the prior batch IDs and policy SHA-256. Removal preserves the registry, journal, and private snapshot. Use the same user and GUI domain for installation and removal.

```bash
capture remove-before
sc scheduler-agent remove | tee "$RUN/remove.json"
capture remove-after
test ! -e "$PLIST" && test ! -L "$PLIST"
shasum -a 256 "$PROJECT/.skillcraft/learning.json"
fixture seed fallback > "$RUN/fallback.seed.json"
```

Inspect the user's process list for a single `learning.py idle-timer` for the disposable project and check that the mechanism is `idle-timer`. Removal should rearm eligible journals without another event.

```bash
ps -ax -o uid=,pid=,command= | awk -v uid="$(id -u)" -v project="$PROJECT" '
    $1 == uid && /learning[.]py idle-timer/ && index($0, project) { print }
' > "$RUN/fallback.processes"
```

Let the new pending batch reach its deadline and run `capture fallback-after`. Require the same batch ID completed once and no active LaunchAgent. To verify process loss separately, seed a distinct `fallback-restart` batch and capture it before its deadline. Terminate only the recorded disposable idle timer PID after confirming its UID, command, and project, then re-arm it through `fixture arm` or the eligible native completion path. Require a different timer PID and completion of the same queued work after re-arming.

After preserving the evidence, stop the test user's remaining timer after the same identity check, and remove the disposable account through the agreed cleanup process. Keep a summary with version, architecture, approved transitions, per-phase timestamps and outcomes, fixture IDs, and hashes. Exclude raw journals and absolute private paths.

## Scope of the evidence

This procedure is a manual acceptance gate. The repository unit tests simulate launchctl. A plist lint and an isolated CLI launch on a test registry do not establish GUI registration, sleep recovery, or behavior across a real restart. Record unavailable transitions and failed or inconclusive phases explicitly.

The zero-item fixture checks resumption and duplicate worker completion with zero publication. To claim an allowed proposal publishes at most once, use a separately approved synthetic proposal and its offline validation in a disposable catalog. Freeze the proposal, policy, expected before and after hashes, and queue ID. Repeat the same delivery across the chosen interruption and subsequent ticks. Require a single terminal publication for that queue ID and exact after hash, a matching native catalog entry, and no new publication on replay. Report this check as pending if it was not run.
