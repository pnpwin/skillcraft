"""Bounded retries of technical failures during approved Learning model calls."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import re
import time

from scripts.learning_automation import options

_current = ContextVar('learning_retries', default=None)
DELAYS = (2, 8)
TRANSIENT = re.compile(r'\b(?:429|502|503|504|timed? out|timeout|temporarily unavailable|'
                       r'rate limit(?:ed)?|connection reset|econnreset|service unavailable)\b', re.I)

WAITING_STATUSES = {
    'authorization_required': 'Authorize the approved model profile for background Reflect',
    'service_unavailable': 'Check the approved Codex CLI or start the enrolled OpenCode service for background Reflect',
}


def waiting_status(statuses):
    return next((status for status in WAITING_STATUSES if status in statuses), None)


def preflight_wait(result):
    if result.get('status') == 'preflight_error' and not result.get('session_id'):
        code = result.get('error_code')
        return code if isinstance(code, str) and code in WAITING_STATUSES else None
    return None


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
        _current.reset(token)


def reserve_quote_retry(config):
    '''Respect the same live policy and early-call budget as a runner retry.'''
    from scripts.learning_after_turn import reserve_attempt

    context = _current.get()
    if not context or not options(config['automation'], 'continuous_learning')['reconsider_on_new_evidence']:
        return False
    db, batch, witness = context
    return not witness or reserve_attempt(db, f'{witness}:retry:request-quote', batch) == 'reserved'


def run(once, prompt, output, model, **kwargs):
    context = _current.get()
    if not context or kwargs.get('mode') not in {'optimizer', 'judge'}:
        return once(prompt, output, model, **kwargs)
    from scripts.runtime import ModelLaunchDenied, require_model_consent
    from scripts.learning_after_turn import release_attempt, reserve_attempt

    db, batch, witness = context
    output = Path(output)
    retry_witness = None
    for index in range(len(DELAYS) + 1):
        try:
            require_model_consent()
            result = once(prompt, output, model, **kwargs)
        except ModelLaunchDenied as error:
            if retry_witness:
                release_attempt(db, retry_witness, batch)
            error.previous_attempts = index
            raise
        if retry_witness and preflight_wait(result):
            release_attempt(db, retry_witness, batch)
            return result
        if not transient(result) or index == len(DELAYS):
            return result
        time.sleep(DELAYS[index])
        try:
            require_model_consent()
        except ModelLaunchDenied as error:
            # The prior call ran. No new reservation has been made yet.
            error.previous_attempts = index + 1
            raise
        if witness:
            retry_witness = _retry_witness(witness, output, index)
            if reserve_attempt(db, retry_witness, batch) != 'reserved':
                return result
        # The final attempt stays at the stable path expected by validators.
        output.rename(output.with_name(f'{output.name}.retry-{index + 1}'))
