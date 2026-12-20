import type { SessionLogItem, TokenUsageInfo, SessionMessageInfo } from '@opencode/client';
export type { SessionLogItem, SessionMessageInfo } from '@opencode/client';

type Counter = number | null;
type Usage = {
  tokens: { input: Counter; output: Counter; reasoning: Counter; cache: { read: Counter; write: Counter } };
  total_tokens: Counter;
  cost: Counter;
  records: number;
};
type RequestOutcome = 'completed' | 'cancelled' | 'error' | 'timeout';

function monotonicMilliseconds(): number {
  return Number(process.hrtime.bigint() / 1000000n);
}

export class RequestTiming {
  private startMs: number | null = null;
  private endMs: number | null = null;
  private outcome: RequestOutcome | null = null;
  private attempts = new Map<string, Set<number>>();
  private throttled: true | null = null;

  start() {
    this.startMs ??= monotonicMilliseconds();
  }

  finish(outcome: RequestOutcome) {
    if (this.startMs === null || this.endMs !== null) return;
    this.endMs = monotonicMilliseconds();
    this.outcome = outcome;
  }

  observe(event: SessionLogItem, sessionID: string) {
    if (event.type === 'log.synced' || !('sessionID' in event.data) || event.data.sessionID !== sessionID) return;
    if (event.type === 'session.retry.scheduled') {
      const { assistantMessageID, attempt } = event.data;
      if (Number.isSafeInteger(attempt) && attempt > 0) {
        const scheduled = this.attempts.get(assistantMessageID) ?? new Set<number>();
        scheduled.add(attempt);
        this.attempts.set(assistantMessageID, scheduled);
      }
    }
    if (event.type === 'session.execution.failed' || event.type === 'session.step.failed' || event.type === 'session.retry.scheduled') {
      if (event.data.error?.status === 429) this.throttled = true;
    }
  }

  report() {
    if (this.startMs === null) return null;
    const retries = [...this.attempts.values()].reduce((sum, attempts) => sum + attempts.size, 0);
    // The existing durable log and projections do not deliver live text deltas.
    return {
      clock: 'monotonic', timer: 'node_hrtime', start_ms: this.startMs, end_ms: this.endMs,
      first_text_ms: null, last_text_ms: null, fragments_ms: null, outcome: this.outcome,
      retries: retries > 0 && Number.isSafeInteger(retries) ? retries : null, throttled: this.throttled,
    };
  }
}
export function isBusy(time: { busy?: number; idle?: number }): boolean {
  return time.busy !== undefined && (time.idle === undefined || time.busy > time.idle);
}
export function emptyUsage(): Usage {
  return { tokens: { input: 0, output: 0, reasoning: 0, cache: { read: 0, write: 0 } }, total_tokens: 0, cost: 0, records: 0 };
}

function addKnown(a: Counter, b: Counter): Counter {
  return a === null || b === null ? null : a + b;
}

export function addUsage(sum: Usage, entry: Usage): Usage {
  sum.tokens.input = addKnown(sum.tokens.input, entry.tokens.input);
  sum.tokens.output = addKnown(sum.tokens.output, entry.tokens.output);
  sum.tokens.reasoning = addKnown(sum.tokens.reasoning, entry.tokens.reasoning);
  sum.tokens.cache.read = addKnown(sum.tokens.cache.read, entry.tokens.cache.read);
  sum.tokens.cache.write = addKnown(sum.tokens.cache.write, entry.tokens.cache.write);
  sum.total_tokens = addKnown(sum.total_tokens, entry.total_tokens);
  sum.cost = addKnown(sum.cost, entry.cost);
  sum.records += entry.records;
  return sum;
}

function usageRecord(tokens: TokenUsageInfo, cost?: number): Usage {
  return {
    tokens,
    total_tokens: tokens.input + tokens.output + tokens.reasoning + tokens.cache.read + tokens.cache.write,
    cost: typeof cost === 'number' && Number.isFinite(cost) && cost >= 0 ? cost : null,
    records: 1,
  };
}

function discardDisputedTokens(total: Usage, first: TokenUsageInfo, next: TokenUsageInfo) {
  const { tokens } = total;
  if (first.input !== next.input) tokens.input = null;
  if (first.output !== next.output) tokens.output = null;
  if (first.reasoning !== next.reasoning) tokens.reasoning = null;
  if (first.cache.read !== next.cache.read) tokens.cache.read = null;
  if (first.cache.write !== next.cache.write) tokens.cache.write = null;
  if ([tokens.input, tokens.output, tokens.reasoning, tokens.cache.read, tokens.cache.write].includes(null)) {
    total.total_tokens = null;
  }
}

/** Reduce only durable records. Session totals are deliberately never added. */
export class Events {
  after = 0;
  seen = new Set<string>();
  calls = new Map<string, { name?: string; input?: Record<string, unknown>; status?: string }>();
  outcome: string | null = null;
  error: unknown = null;
  policyBlocked = false;
  executor: Usage | null = null;
  maintenance: Usage | null = null;
  private readonly steps = new Map<string, { tokens: TokenUsageInfo; cost?: number }>();
  projectionFallback = false;

  private recordStep(id: string, tokens?: TokenUsageInfo, cost?: number): boolean {
    const previous = this.steps.get(id);
    if (previous) {
      const aggregate = this.executor!;
      if (cost !== undefined && previous.cost !== cost) aggregate.cost = null;
      if (tokens) discardDisputedTokens(aggregate, previous.tokens, tokens);
      return false;
    }
    if (!tokens) return false;
    this.steps.set(id, { tokens: { ...tokens, cache: { ...tokens.cache } }, cost });
    addUsage(this.executor ??= emptyUsage(), usageRecord(tokens, cost));
    return true;
  }

  accept(event: SessionLogItem): boolean {
    if (event.type === 'log.synced') {
      this.after = Math.max(this.after, event.seq ?? 0);
      return false;
    }
    if (this.seen.has(event.id) || event.durable.seq <= this.after) return false;
    this.seen.add(event.id);
    this.after = event.durable.seq;
    const d = event.data;
    if (event.type.startsWith('session.tool.') && 'assistantMessageID' in d && 'id' in d) {
      const key = `${d.sessionID}/${d.assistantMessageID}/${d.id}`;
      const call = this.calls.get(key) ?? {};
      if (event.type === 'session.tool.input.started') call.name = event.data.name;
      if (event.type === 'session.tool.called') call.input = event.data.input;
      if (event.type === 'session.tool.success') call.status = event.data.executed === false ? 'unexecuted' : 'success';
      if (event.type === 'session.tool.failed') {
        call.status = 'failed';
        if (/permission|denied|rejected/i.test(JSON.stringify(event.data.error))) this.policyBlocked = true;
      }
      this.calls.set(key, call);
    }
    if (event.type === 'session.execution.started') this.outcome = null;
    if (event.type === 'session.execution.succeeded') this.outcome = 'completed';
    if (event.type === 'session.execution.interrupted') this.outcome = 'interrupted';
    if (event.type === 'session.execution.failed') {
      this.outcome = 'execution_error';
      this.error = event.data.error;
    }
    if (event.type === 'session.step.ended') {
      const { assistantMessageID, tokens, cost } = event.data;
      this.recordStep(assistantMessageID, tokens, cost);
    }
    if (event.type === 'session.usage.recorded') {
      const { tokens, cost } = event.data;
      addUsage(this.maintenance ??= emptyUsage(), usageRecord(tokens, cost));
    }
    return true;
  }
  /** V2.2.6 can return only log.synced on replay. Reconcile durable projections. */
  reconcile(messages: SessionMessageInfo[], sessionID: string) {
    for (const m of messages) {
      if (m.type === 'idle') {
        this.outcome = m.outcome === 'succeeded' ? 'completed' : m.outcome === 'failed' ? 'execution_error' : 'interrupted';
        this.error = m.error ?? null;
      }
      if (m.type !== 'assistant') continue;
      for (const p of m.content) {
        if (p.type !== 'tool') continue;
        const state = p.state;
        const key = `${sessionID}/${m.id}/${p.id}`;
        const unexecuted = this.calls.get(key)?.status === 'unexecuted';
        const call = { name: p.name, input: 'input' in state && typeof state.input === 'object' ? state.input : undefined,
          status: unexecuted ? 'unexecuted'
            : state.status === 'completed' ? 'success' : state.status === 'error' ? 'failed' : state.status };
        this.calls.set(key, call);
        if (state.status === 'error' && /permission|denied|rejected/i.test(JSON.stringify(state))) this.policyBlocked = true;
      }
      if (m.time.completed && this.recordStep(m.id, m.tokens, m.cost)) this.projectionFallback = true;
    }
  }
  triggered(id: string | undefined, complete: boolean): boolean | null {
    if (!id) return null;
    const attempts = [...this.calls.values()].filter(c => c.name === 'skill');
    if (attempts.some(c => c.input?.id === id && c.status === 'success')) return true;
    return complete && attempts.length === 0 ? false : null;
  }
}
