import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { registerHooks } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PassThrough } from 'node:stream';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import {
  admitTurnTiming, collectStreamTiming, nativeTerminalTiming, turnTiming, turnUsage,
} from '../../plugins/skillcraft/src/opencode/learning.js';

const user = { id: 'user', type: 'user', time: { created: 100 } };
const assistant = {
  id: 'assistant', type: 'assistant', time: { created: 105, completed: 180 },
  content: [{ type: 'text', text: 'one two' }],
  model: { providerID: 'example', id: 'example/model' },
};
const turn = { user, final: assistant };
const timeline = [user, assistant];
const event = (type, created, data, id = type + created) => ({ type, id, created, data });

function state() {
  return { timingAdmissions: new Map(), timingTerminals: new Set(), streamTiming: new Map(), completed: new Set() };
}
function acceptUser(current) {
  admitTurnTiming(current, user.id, event('session.inbox.delivered', 101, { inboxID: user.id }));
}
function textEvent(type, created, payload = {}, id) {
  return event('session.text.' + type, created, { assistantMessageID: assistant.id, ordinal: 1, ...payload }, id);
}
const finish = event('session.execution.succeeded', 200, {});

test('an enqueue for a restored or closed user cannot open a live window', () => {
  const enqueue = event('session.inbox.enqueued', 99, { inboxID: user.id, item: { type: 'user' } });
  for (const known of [
    { cursor: user.id },
    { retry: new Set([user.id]) },
    { accepted: new Set([user.id]) },
    { abandoned: new Map([[user.id, true]]) },
    { excluded: new Set([user.id]) },
  ]) {
    const current = { ...state(), ...known };
    admitTurnTiming(current, user.id, enqueue);
    assert.equal(current.timingAdmissions.size, 0);
  }
});

test('reports only nonblank native deltas within a proven complete text stream', () => {
  const current = state();
  acceptUser(current);
  const first = textEvent('delta', 120, { delta: 'one' });
  for (const sample of [
    textEvent('started', 110),
    first, first,
    textEvent('delta', 125, { delta: ' ' }),
    textEvent('delta', 130, { delta: 'two' }),
    textEvent('ended', 145, { text: 'one two' }),
  ]) assert.equal(collectStreamTiming(current, sample), true);
  const terminal = nativeTerminalTiming(current, [turn], finish);
  assert.deepEqual(turnTiming(turn, timeline, current, terminal), {
    clock: 'wall', start_ms: 100, end_ms: 200, live: true, outcome: 'completed',
    first_text_ms: 120, last_text_ms: 130, fragments_ms: [120, 130],
    provider: 'example', model: 'example/model',
  });
  const conflicting = turnTiming(turn, [...timeline, {
    ...assistant, content: [{ type: 'text', text: 'disputed' }],
    model: { ...assistant.model, id: 'different-model' },
  }], current, terminal);
  assert.equal(conflicting.fragments_ms, undefined);
  assert.equal(conflicting.model, undefined);
  assert.equal(nativeTerminalTiming(current, [turn], finish), undefined);
  assert.equal(collectStreamTiming(current, event('session.reasoning.delta', 110, {})), false);
});

test('drops fragment boundaries for missing and contradictory deliveries', () => {
  for (const conflict of [false, true]) {
    const current = state();
    acceptUser(current);
    for (const sample of [
      textEvent('started', 110),
      textEvent('delta', 120, { delta: 'one' }, 'first'),
      ...(conflict ? [textEvent('delta', 121, { delta: 'one' }, 'first'),
        textEvent('delta', 130, { delta: ' two' })] : []),
      textEvent('ended', 145, { text: 'one two' }),
    ]) collectStreamTiming(current, sample);
    const terminal = nativeTerminalTiming(current, [turn], finish);
    assert.equal(turnTiming(turn, timeline, current, terminal).fragments_ms, undefined);
  }
});

test('reports monotonic boundaries only for complete text from one live subscription', () => {
  const scope = { valid: true };
  const arrival = (ms, subscription = scope) => ({ ms, scope: subscription });
  const current = state();
  admitTurnTiming(current, user.id, event('session.inbox.delivered', 101, { inboxID: user.id }), arrival(1000));
  const delta = textEvent('delta', 120, { delta: 'one' });
  for (const [sample, ms] of [
    [textEvent('started', 110), 1010], [delta, 1020], [delta, 1027],
    [textEvent('delta', 125, { delta: ' ' }), 1030],
    [textEvent('delta', 130, { delta: 'two' }), 1040],
    [textEvent('ended', 145, { text: 'one two' }), 1050],
  ]) collectStreamTiming(current, sample, arrival(ms));
  const terminal = nativeTerminalTiming(current, [turn], finish, arrival(1100));
  assert.deepEqual(turnTiming(turn, timeline, current, terminal).delivery, {
    start_ms: 1000, end_ms: 1100, fragments_ms: [1020, 1040],
  });
  collectStreamTiming(current, { ...delta, data: { ...delta.data, delta: 'ten' } }, arrival(1060));
  assert.deepEqual(turnTiming(turn, timeline, current, terminal).delivery, { start_ms: 1000, end_ms: 1100 });
  scope.valid = false;
  assert.equal(turnTiming(turn, timeline, current, terminal).delivery, undefined);
});

test('reconciliation and native terminal events without a direct admission carry no live claim', () => {
  const current = state();
  const terminal = nativeTerminalTiming(current, [turn], finish);
  assert.deepEqual(turnTiming(turn, timeline, current, terminal), {
    clock: 'wall', start_ms: 100, end_ms: 200, outcome: 'completed', provider: 'example', model: 'example/model',
  });
  assert.deepEqual(turnTiming(turn, timeline, current), {
    clock: 'wall', start_ms: 100, outcome: 'completed', provider: 'example', model: 'example/model',
  });
  acceptUser(current);
  assert.equal(nativeTerminalTiming(current, [turn], event('session.execution.succeeded', 175, {})), undefined);
  const queued = { user: { id: 'newer', time: { created: 190 } } };
  assert.equal(nativeTerminalTiming(current, [turn, queued], event('session.execution.succeeded', 201, {})), undefined);
});

test('retry and failure events outside a turn do not label it as throttled', () => {
  const current = state();
  acceptUser(current);
  for (const [type, created] of [['session.retry.scheduled', 99], ['session.step.failed', 201]]) {
    collectStreamTiming(current, event(type, created, {
      assistantMessageID: assistant.id, attempt: 1, error: { status: 429 },
    }));
  }
  const metrics = turnTiming(turn, timeline, current, nativeTerminalTiming(current, [turn], finish));
  assert.equal(metrics.retries, undefined);
  assert.equal(metrics.throttled, undefined);
});

test('cancellation and HTTP 429 require specific native evidence', () => {
  const current = state();
  const abandoned = { user, abandoned: true };
  acceptUser(current);
  for (const attempt of [1, 2, 2]) {
    collectStreamTiming(current, event('session.retry.scheduled', 170 + attempt, {
      assistantMessageID: assistant.id, attempt, error: { status: 429 },
    }));
  }
  const terminal = nativeTerminalTiming(current, [abandoned], event('session.execution.interrupted', 200, { reason: 'user' }));
  const actual = turnTiming(abandoned, timeline, current, terminal);
  assert.equal(actual.outcome, 'cancelled');
  assert.equal(actual.live, true);
  assert.equal(actual.retries, 2);
  assert.equal(actual.throttled, true);
  assert.equal(actual.first_text_ms, undefined);
  const unbound = turnTiming({ user, failed: true }, [user, { ...assistant, error: { message: '429' } }], state());
  assert.equal(unbound.outcome, 'error');
  assert.equal(unbound.throttled, undefined);
});

test('native USD cost is summed once per complete step and omitted on conflict', () => {
  const step = { ...assistant, tokens: { input: 2, output: 4 }, cost: 0.125 };
  assert.deepEqual(turnUsage([step, step, { ...step, id: 'other', cost: 0.25 }]), {
    input_tokens: 4, output_tokens: 8, cost_usd: 0.375,
  });
  assert.deepEqual(turnUsage([step, { ...step, cost: 1 }]), { input_tokens: 2, output_tokens: 4 });
  assert.deepEqual(turnUsage([{ ...step, tokens: undefined }]), { cost_usd: 0.125 });
});

for (const [relative, userStatus] of [[false, 'inserted'], [true, 'inserted'], [true, 'duplicate']]) {
  test(`live subscriber orders arrival and capture (relative: ${relative}, user receipt: ${userStatus})`, { timeout: 5000 }, async (t) => {
    await assertLiveSubscription(t, relative, userStatus);
  });
}

test('Bun clock jump across a live request keeps wall evidence but drops alignment', { timeout: 5000 }, async (t) => {
  await assertLiveSubscription(t, true, 'inserted', true);
});

test('replayed events older than a fresh subscription cannot turn history into a live request', { timeout: 5000 }, async (t) => {
  await assertLiveSubscription(t, true, 'inserted', false, true);
});

async function assertLiveSubscription(t, relative, userStatus, discontinuity = false, replay = false) {
  const project = await mkdtemp(join(tmpdir(), 'skillcraft-opencode-timing-'));
  t.after(() => rm(project, { recursive: true, force: true }));
  const bin = join(project, 'skillcraft', 'venv', 'bin');
  await mkdir(bin, { recursive: true });
  await writeFile(join(bin, 'python'), '', { mode: 0o700 });
  const savedEnvironment = { ...process.env };
  process.env.XDG_DATA_HOME = project;
  process.env.SKILLCRAFT_LEARNING_INTERNAL = '1';
  delete process.env.SKILLCRAFT_VENV;
  t.after(() => {
    for (const key of ['XDG_DATA_HOME', 'SKILLCRAFT_LEARNING_INTERNAL', 'SKILLCRAFT_VENV']) {
      if (savedEnvironment[key] === undefined) delete process.env[key];
      else process.env[key] = savedEnvironment[key];
    }
  });
  const adapter = new URL('../../plugins/skillcraft/opencode.js', import.meta.url);
  adapter.searchParams.set('timing', project);
  const native = new URL('../../plugins/skillcraft/src/opencode/learning.js', import.meta.url);
  native.searchParams.set('timing', project);
  const observations = [];
  const assisted = Promise.withResolvers();
  const recoveredAssistant = Promise.withResolvers();
  let now, stream;
  const fixture = Symbol.for('opencode-timing-fixture');
  globalThis[fixture] = {
    deliveryClock: {
      relative, now: () => now,
      wall: () => 1800000000000 + now + (discontinuity && now >= 1040 ? 30000 : 0),
    },
    spawnBounded: async (_executable, args, _options, { input } = {}) => {
      if (args[3] === '-c') return { code: 0, stdout: '3.14.0 final 0\n' };
      if (args[2] === 'inventory') return { code: 0, stdout: '[]' };
      if (args[2] !== 'observe') return null;
      const observation = JSON.parse(input);
      if (!observation.opencode_cursor) observations.push(observation);
      if (observation.role === 'assistant') {
        if (observation.turn === user.id) assisted.resolve(observation);
        else recoveredAssistant.resolve(observation);
      }
      const currentUser = observation.role === 'user' && observation.turn === user.id;
      if (currentUser) now = 1008;
      return { code: 0, stdout: JSON.stringify({ status: currentUser ? userStatus : 'inserted' }) };
    },
  };
  t.after(() => delete globalThis[fixture]);
  const modules = new Map([
    ['@opencode/plugin', 'export const Plugin = { define: (plugin) => plugin }; export const Skill = { ID: { make: (id) => id } };'],
    ['@opencode/client', 'export const OpenCode = {};'],
    ['@opencode/client/service', 'export const fallback = () => null; export const Service = {};'],
    ['yaml', 'export const parse = () => ({ name: "skillcraft", description: "Fixture" });'],
    ['./src/opencode/learning.js', `
      export * from ${JSON.stringify(native.href)};
      const fixture = globalThis[Symbol.for('opencode-timing-fixture')];
      export const { spawnBounded, deliveryClock } = fixture;
    `],
  ]);
  const loader = registerHooks({
    resolve(specifier, context, nextResolve) {
      if (context.parentURL !== adapter.href || !modules.has(specifier)) return nextResolve(specifier, context);
      return { url: `data:text/javascript,${encodeURIComponent(modules.get(specifier))}`, shortCircuit: true };
    },
  });
  let plugin;
  try {
    ({ default: plugin } = await import(adapter.href));
  } finally {
    loader.deregister();
  }
  const location = { directory: project };
  let messages = [];
  const hooks = new Map();
  let blockContext;
  const hook = async (name, callback) => {
    hooks.set(name, callback);
    return { dispose() {} };
  };
  const dispose = await plugin.setup({
    location,
    session: {
      get: async () => ({ id: 'session', location }),
      context: async () => {
        const snapshot = messages;
        await blockContext;
        return snapshot;
      },
      list: async () => ({ data: [{ id: 'session' }] }), hook,
    },
    event: {
      subscribe({ signal }) {
        const connection = new PassThrough({ objectMode: true });
        signal.addEventListener('abort', () => connection.destroy(), { once: true });
        stream = connection;
        return connection;
      },
    },
    skill: { transform: async () => {}, list: async () => ({ data: [] }) },
    tool: { hook },
  });
  t.after(dispose);
  await setImmediate();
  const wall = Date.now() - (replay ? 60000 : 0);
  const emit = async (sample, ms) => {
    now = ms;
    stream.write({ ...sample, created: wall + sample.created, data: { sessionID: 'session', ...sample.data } });
    await setImmediate();
  };
  const projectedUser = { ...user, time: { created: wall + 100 } };
  const projectedAssistant = { ...assistant, time: { created: wall + 105, completed: wall + 180 } };
  await emit(event('session.inbox.enqueued', 99, { inboxID: user.id, item: { type: 'user' } }), 1000);
  messages = [projectedUser];
  now = 1005;
  await hooks.get('experimental.model.resolve')({
    sessionID: 'session', kind: 'primary', model: assistant.model,
  });
  const observedUser = observations.find(({ role }) => role === 'user');
  assert.equal(observedUser.capture_facts?.journal?.timing?.live, replay ? undefined : true);
  assert.equal(observedUser.capture_facts?.journal?.timing?.provider, replay ? undefined : 'example');
  const gate = Promise.withResolvers();
  blockContext = gate.promise;
  await emit(event('session.inbox.delivered', 101, { inboxID: user.id }), 1010);
  await emit(event('session.retry.scheduled', -5000, {
    assistantMessageID: assistant.id, attempt: 1, error: { status: 429 },
  }), 1012);
  await emit(textEvent('started', 110), 1015);
  await emit(textEvent('delta', 120, { delta: 'one' }), 1020);
  await emit(textEvent('delta', 130, { delta: ' two' }), 1040);
  await emit(textEvent('ended', 145, { text: 'one two' }), 1045);
  messages = [projectedUser, { ...projectedAssistant, finish: 'stop', cost: 0.125 }];
  await emit(finish, 1100);
  assert.equal(observations.some(({ role }) => role === 'assistant'), false);
  now = 3000;
  blockContext = undefined;
  gate.resolve();
  const observedAssistant = await assisted.promise;
  const timing = observedAssistant.capture_facts.journal.timing;
  assert.equal(timing.retries, undefined);
  assert.equal(timing.throttled, undefined);
  if (replay) {
    assert.equal(timing.live, undefined);
    assert.equal(timing.delivery, undefined);
    assert.equal(timing.fragments_ms, undefined);
    return;
  }
  assert.equal(timing.live, true);
  assert.deepEqual(timing.fragments_ms, [wall + 120, wall + 130]);
  assert.deepEqual(timing.delivery, (discontinuity || relative && userStatus === 'duplicate') ? undefined : {
    start_ms: 1000, end_ms: 1100, fragments_ms: [1020, 1040],
    ...(relative ? { anchor_before_ms: 1005, anchor_after_ms: 1008 } : {}),
  });
  assert.equal(observedAssistant.capture_facts.journal.usage.cost_usd, 0.125);
  messages.push(
    { ...user, id: 'recovered-user', time: { created: 220 } },
    { ...assistant, id: 'recovered-assistant', time: { created: 225, completed: 240 }, finish: 'stop' },
  );
  stream.end();
  const recovered = await recoveredAssistant.promise;
  assert.equal(recovered.capture_facts.journal.timing.live, undefined);
  assert.equal(recovered.capture_facts.journal.timing.fragments_ms, undefined);
  assert.equal(recovered.capture_facts.journal.timing.delivery, undefined);
}
