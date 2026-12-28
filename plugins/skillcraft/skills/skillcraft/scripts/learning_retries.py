"""Bounded retries of technical failures during approved Learning model calls."""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import json
from pathlib import Path
import re
import time

from scripts.learning_automation import options
from scripts import learning_dispatch as dispatch
from scripts.scheduler_opencode import UNAVAILABLE as OPENCODE_UNAVAILABLE
from scripts.utils import digest, read_json, write_json

_current = ContextVar('learning_retries', default=None)
_retry_number = ContextVar('learning_retry_number', default=0)
DELAYS = (2, 8)
TRANSIENT = re.compile(r'\b(?:429|502|503|504|timed? out|timeout|temporarily unavailable|'
                       r'rate limit(?:ed)?|connection reset|econnreset|service unavailable)\b', re.I)

WAITING_STATUSES = {
    'authorization_required': 'Authorize the approved model profile for background Reflect',
    'service_unavailable': 'Check the approved Codex CLI or start the enrolled OpenCode service for background Reflect',
    'opencode_unavailable': OPENCODE_UNAVAILABLE,
}


# Also recognize blockers written before structured model diagnostics.
LEGACY_NO_MODEL = 'Configure an approved model for reflection'
LEGACY_FAILED_RETRY = 'A reflection call failed and its retry could not start. Check the approved model profile.'
LEGACY_ATTEMPT_USED = 'This affirmed lesson already used its after-turn model attempt'
INTERRUPTED = ('Interrupted Reflect result is incomplete or differs from the current inputs. '
               'Inspect the local batch and model history before any manual retry.')


def reflect_failure(category, reason, *, status='blocked', dispatch='unknown', retry='review_required'):
    """Only pass local categories and advice. A budget entry is not a provider receipt."""
    return {'status': status, 'reason': reason,
            'model_failure': {'category': category, 'dispatch': dispatch, 'retry': retry,
                              'provider_charge': 'none' if dispatch == 'not_sent' else 'unknown'}}


def missing_model(config, *, scheduled=True):
    if config.get('task_profile') is not None:
        category = 'no_common_model'
        reason = 'Check that the project and the Hermes profile approve the same Reflect model.'
    elif config.get('managed_defaults'):
        category = 'waiting_for_native_model'
        reason = 'No native model recorded. Complete a turn in the enrolled client and check Learning status.'
    else:
        category = 'no_approved_model'
        reason = 'Configure a Reflect model and re-enable Learning for this project.'
    if scheduled:
        return reflect_failure(category, reason + ' Eligible evidence can return on the next approved schedule.',
                               status='reflection_preflight_error', dispatch='not_sent', retry='after_approval')
    return reflect_failure(category, reason + ' Inspect the original review before new work.', dispatch='not_sent')


def prior_attempt(db, state, batch, slot, *, retry_only=False):
    """Never infer zero attempts from a missing response or a withdrawn grant."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='after_turn_attempts'").fetchone() and db.execute(
            "SELECT 1 FROM after_turn_attempts WHERE batch_id=?", (batch,)).fetchone():
        return True
    if state is None or not slot or slot in {'.', '..'} or Path(slot).name != slot:
        return True
    folder = Path(state) / 'batches' / str(batch) / slot
    try:
        # A temporarily unreadable slot cannot prove that the call never started.
        return any(entry.name.startswith('reflector.retry-') or (not retry_only and entry.name == 'reflector')
                   for entry in folder.iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return True


def interrupted_inputs(db, state):
    """An incomplete result is a batch receipt, never a lesson. A new approval must not replay it."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_batch_items'").fetchone():
        return set()
    held = set()
    for batch, slot, ids, item_status, saved in db.execute(
        "SELECT batch_id,name,row_ids,status,result FROM learning_batch_items "
        "WHERE operation='reflect' AND source_table='observations' AND (status='blocked' OR "
        "(status='done' AND json_valid(result) AND json_extract(result,'$.status') IN "
        "('blocked','approval_changed','reflection_preflight_error','authorization_required',"
        "'service_unavailable','opencode_unavailable')))"):
        result = json.loads(saved) if item_status == 'done' else {}
        candidate = result.get('candidate') or {}
        failure = candidate.get('model_failure') or {}
        reason = candidate.get('reason')
        unresolved = (failure.get('category') == 'interrupted' or candidate.get('started_attempt')
                      or reason in (INTERRUPTED, LEGACY_FAILED_RETRY, LEGACY_ATTEMPT_USED))
        if not unresolved and not failure:
            # Older workers could leave only an item error, or report only
            # the last preflight while a previous retry slot still held a call.
            preflight = result.get('status') in ('reflection_preflight_error', *WAITING_STATUSES)
            unresolved = prior_attempt(db, state, batch, slot, retry_only=preflight)
        if unresolved:
            held.update(json.loads(ids))
    return held


def failed_response(run, *, fresh):
    status = run.get('status')
    category = 'unknown'
    if status in ('timeout', 'timed_out'):
        category = 'timeout'
    elif status in ('interrupted', 'cancelled', 'canceled'):
        category = 'interrupted'
    elif status == 'rate_limited' or run.get('error_code') == 'rate_limited':
        category = 'rate_limited'
    elif status == 'failed' and run.get('harness') == 'codex' and run.get('error_code') == 'transient_transport':
        category = 'transient_transport'
    # Only a current native turn acknowledgement demonstrates dispatch. A
    # session, a local grant or an unverified saved failure alone cannot.
    client = run.get('harness')
    receipt = run.get('prompt_id' if client == 'opencode' else 'turn_id')
    confirmed = fresh and client in ('codex', 'opencode', 'hermes') and isinstance(receipt, str) and receipt.strip()
    reason = 'The reflection model did not complete.'
    if client == 'codex' and category == 'interrupted' and run.get('error_code') == 'blank_output':
        reason = 'Codex Reflect stopped after sustained blank output.'
    return reflect_failure(category, reason + ' Inspect the batch and model history before starting new work.',
                           dispatch='sent' if confirmed else 'unknown')


def reflect_status(saved):
    """Old clients recorded an unavailable model as a completed, blocked item."""
    result = json.loads(saved or '{}')
    candidate = result.get('candidate')
    if (result.get('status') == 'blocked' and isinstance(candidate, dict)
            and candidate.get('reason') == LEGACY_NO_MODEL):
        return 'reflection_preflight_error'
    return result.get('status')


def waiting_status(statuses):
    return next((status for status in WAITING_STATUSES if status in statuses), None)


def preflight_wait(result):
    if result.get('status') == 'preflight_error' and not result.get('session_id'):
        code = result.get('error_code')
        return code if isinstance(code, str) and code in WAITING_STATUSES else None
    return None


def saved_preflight(folder, run, state, *, original=None):
    """A preflight receipt cannot reverse evidence of an admitted Reflect call."""
    from scripts.learning import read_regular

    if not isinstance(run, dict) or run.get('status') != 'preflight_error' or not run.get('run_id'):
        return False
    # Recovery can switch between scheduled and explicit work. Inspect the
    # original request independently of which worker is resuming it.
    pending = folder / 'request.pending.json'
    if pending.exists() or pending.is_symlink():
        return dispatch.prepared(folder, run['run_id'], original=original, state=state)
    # Foreground clients write empty response and usage files even before
    # submission. Require the parent's record of an unstarted request.
    hashes = run.get('evidence_hashes')
    if not isinstance(hashes, dict) or (answer := read_regular(folder / 'response.txt')) and answer[0]:
        return False
    records = {}
    for name in ('request.json', 'timing.json'):
        raw = read_regular(folder / name)
        if not raw or sha256(raw[0]).hexdigest() != hashes.get(name):
            return False
        records[name] = json.loads(raw[0])
    request, timing = records['request.json'], records['timing.json']
    return (isinstance(request, dict) and request.get('run_id') == run['run_id']
            and request.get('output') == str(original or folder)
            and request.get('admission_required') is False
            and isinstance(timing, dict) and 'request' in timing and timing['request'] is None)


def release_unstarted_attempt(db, witness, batch, output, *, retry_base=None):
    """Release the reservation matching the stable run after a confirmed preflight."""
    from scripts.learning_after_turn import release_attempt

    retry = next((index for index in reversed(range(len(DELAYS)))
                  if output.with_name(f'{output.name}.retry-{index + 1}').is_dir()), None)
    if witness:
        reservation = witness if retry is None else _retry_witness(retry_base or witness, output, retry)
        release_attempt(db, reservation, batch)
    elif retry is not None and (context := _current.get()) and context[:2] == (db, batch) and context[2]:
        # An automatic lesson replay owns one base reservation across the batch.
        # Its caller settles that base separately after checking all model runs.
        release_attempt(db, _retry_witness(context[2], output, retry), batch)
    return retry is not None


def _retry_witness(witness, output, index):
    return f'{witness}:retry:{output.name}:{index}'


def transient(result):
    status = result.get('status')
    if status == 'failed' and result.get('harness') == 'codex' and result.get('error_code') == 'transient_transport':
        return True
    if status in {'timeout', 'runner_lost', 'rate_limited', 'timed_out'}:
        return True
    return status in {'error', 'failed', 'runner_error', 'api_error', 'provider_error'} and bool(
        TRANSIENT.search(str(result.get('error', ''))))


@contextmanager
def retry_policy(config, db, batch_id, witness=None):
    settings = options(config['automation'], 'scheduler')
    active = (config.get('continuous_v1') and settings['retry_transient_errors']
              and config['automation'].get('reflect'))
    token = _current.set((db, batch_id, witness) if active else None)
    try:
        yield
    finally:
        from scripts.learning_dispatch import clear

        clear()
        _current.reset(token)


def reserve_quote_retry(config):
    '''Respect the same live policy and early-call budget as a runner retry.'''
    from scripts.learning_after_turn import reserve_attempt

    context = _current.get()
    if not context or not options(config['automation'], 'continuous_learning')['reconsider_on_new_evidence']:
        return False
    db, batch, witness = context
    return not witness or reserve_attempt(db, f'{witness}:retry:request-quote', batch) == 'reserved'


def _binding(context, prompt, model, harness):
    _, batch, witness = context
    fields = [batch, witness, prompt, model, harness]
    return sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def retry_point(output, prompt, model, harness):
    """Continue only an explicitly scheduled retry of these exact inputs.

    The previous response can still be at the stable path or already archived
    if the worker exited while preparing the next native client.
    """
    worker = dispatch.current()
    if not worker:
        return None
    dispatch.retire_prepared(output)
    context = _current.get()
    if output.resolve() != output or not output.is_relative_to(worker.config['state']):
        return None
    path = output
    if not path.exists():
        for n in reversed(range(1, len(DELAYS) + 1)):
            previous = output.with_name(f'{output.name}.retry-{n}')
            if previous.exists() or previous.is_symlink():
                path = previous
                break
    receipt, run = path / 'retry-pending.json', path / 'run.json'
    if (not context or path.is_symlink() or not receipt.is_file() or receipt.is_symlink()
            or receipt.stat().st_nlink != 1 or not run.is_file() or run.is_symlink() or run.stat().st_nlink != 1):
        if path != output or receipt.exists() or receipt.is_symlink():
            raise ValueError('Interrupted Learning retry has incomplete or unapproved evidence')
        return None
    saved = read_json(receipt)
    if not isinstance(saved, dict):
        raise ValueError('Invalid interrupted retry receipt')
    index = saved.get('index')
    if (type(index) is not int or not 0 <= index < len(DELAYS)
            or path not in (output, output.with_name(f'{output.name}.retry-{index + 1}'))
            or saved.get('binding') != _binding(context, prompt, model, harness)
            or saved.get('response') != digest(run)):
        raise ValueError('Interrupted Learning retry no longer matches its input or previous result')
    result = read_json(run)
    if not isinstance(result, dict) or not transient(result):
        raise ValueError('Interrupted Learning retry has no transient failure')
    return index, result


def retry_number():
    return _retry_number.get()


def run(once, prompt, output, model, *, retry_transient=True, **kwargs):
    context = _current.get()
    if kwargs.get('mode') not in {'optimizer', 'judge'}:
        return once(prompt, output, model, **kwargs)
    if not context:
        # A change in retry policy must not turn a saved retry into a new call.
        if dispatch.current():
            retry_point(Path(output), prompt, model, kwargs.get('harness', 'opencode'))
        return once(prompt, output, model, **kwargs)
    from scripts.runtime import ModelLaunchDenied, require_model_consent
    from scripts.learning_after_turn import release_attempt, reserve_attempt

    db, batch, witness = context
    output = Path(output)
    retry_witness = None
    harness = kwargs.get('harness', 'opencode')
    saved = retry_point(output, prompt, model, harness)
    for index in range(saved[0] if saved else 0, len(DELAYS) + 1):
        try:
            require_model_consent()
            if saved:
                result = saved[1]
                saved = None
            else:
                number = _retry_number.set(index)
                try:
                    result = once(prompt, output, model, **kwargs)
                finally:
                    _retry_number.reset(number)
        except ModelLaunchDenied as error:
            # A native reconnect can be denied after this attempt's first
            # admission. Retain its charge as well as earlier attempts.
            if retry_witness and not error.previous_attempts:
                release_attempt(db, retry_witness, batch)
                if dispatch.current() is None:
                    # Explicit retries were prepaid in their own transaction.
                    # A stop in the caller must not roll back this refund.
                    db.commit()
            error.previous_attempts += index
            raise
        if retry_witness and preflight_wait(result):
            release_attempt(db, retry_witness, batch)
            return result
        if not retry_transient or not transient(result) or index == len(DELAYS):
            return result
        if dispatch.current() and (output / 'run.json').is_file():
            write_json(output / 'retry-pending.json', {
                'index': index, 'binding': _binding(context, prompt, model, harness),
                'response': digest(output / 'run.json'),
            })
        time.sleep(DELAYS[index])
        try:
            from scripts.learning_dispatch import before_attempt

            before_attempt(model, kwargs)
            require_model_consent()
        except ModelLaunchDenied as error:
            # The prior call ran. No new reservation has been made yet.
            error.previous_attempts = index + 1
            raise
        if witness:
            retry_witness = _retry_witness(witness, output, index)
            reservation = reserve_attempt(db, retry_witness, batch)
            if reservation == 'limit' and dispatch.current():
                raise dispatch.Deferred('deferred_budget')
            if reservation != 'reserved':
                return result
        # The final attempt stays at the stable path expected by validators.
        if output.exists():
            output.rename(output.with_name(f'{output.name}.retry-{index + 1}'))
