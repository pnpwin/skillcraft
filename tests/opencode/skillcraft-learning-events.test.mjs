import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { chmod, mkdir, mkdtemp, readFile, realpath, rm, symlink, writeFile } from 'node:fs/promises';
import { registerHooks } from 'node:module';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import test from 'node:test';
import { packagedPythonMinimum } from '../../plugins/skillcraft/src/opencode/learning.js';
import { completedModelSteps, completedToolEvents, confirmedNewUserTurn, confirmedSkillRead, homeLearningModel, homeSkillcraftPackage, initialCursor, inventoryBeforeCompletion, learningEventPhase, learningEventTypes, localServiceEndpoint, projectionAnchor, reconcileProjection } from '../../plugins/skillcraft/src/opencode/learning.js';

async function openCaptureFixture(t, { version = '3.14.0 final 0', rejectContext = false } = {}) {
  const project = await mkdtemp(join(tmpdir(), 'skillcraft-opencode-capture-'));
  t.after(() => rm(project, { recursive: true, force: true }));
  const path = join(project, 'SKILL.md');
  const body = 'Fixture instructions';
  await writeFile(path, body);
  const enrolled = { path, hash: createHash('sha256').update(body).digest('hex'), snapshot_hash: 'fixture' };
  const skill = { id: 'fixture', path, content: body };
  const content = [{ type: 'text', text: [
    '<skill_content name="fixture">', '# Skill: fixture', '', body, '',
    `Base directory for this skill: ${project}`,
    'Relative paths in this skill (e.g., scripts/, reference/) are relative to this base directory.',
    'Note: file list is sampled.', '', '<skill_files>', '', '</skill_files>', '</skill_content>',
  ].join('\n') }];
  const capture = {
    messages: [],
    observed: [],
    pythonCalls: [],
    version,
    receipt: (input) => ({ status: input.role === 'abandoned' ? 'abandoned' : 'inserted' }),
  };
  const venv = join(project, 'venv');
  await mkdir(join(venv, 'bin'), { recursive: true });
  capture.python = join(venv, 'bin', 'python');
  await writeFile(capture.python, '', { mode: 0o700 });
  const previousVenv = process.env.SKILLCRAFT_VENV;
  process.env.SKILLCRAFT_VENV = venv;
  t.after(() => {
    if (previousVenv === undefined) delete process.env.SKILLCRAFT_VENV;
    else process.env.SKILLCRAFT_VENV = previousVenv;
  });
  const hookSlot = Symbol.for('skillcraft-opencode-capture-fixture');
  globalThis[hookSlot] = {
    spawnBounded: async (executable, args, options, { input, timeoutMs } = {}) => {
      capture.pythonCalls.push({ executable, args, input, timeoutMs });
      if (args[3] === '-c') {
        capture.probeOptions = options;
        return capture.version ? { code: 0, stdout: `${capture.version}\n` } : null;
      }
      if (args[2] === 'inventory') return { code: 0, stdout: JSON.stringify([enrolled]) };
      if (args[2] !== 'observe') return null;
      assert.equal(options.env.SKILLCRAFT_CAPTURE_RECEIPT, '2');
      const observation = JSON.parse(input);
      if (!observation.opencode_cursor) capture.observed.push(observation);
      return { code: 0, stdout: JSON.stringify(capture.receipt(observation)) };
    },
    consumeWithReconnect: async (_subscribe, consume, _signal, { onConnected }) => {
      capture.emit = consume;
      await onConnected();
    },
  };
  t.after(() => { delete globalThis[hookSlot]; });
  const adapter = new URL('../../plugins/skillcraft/opencode.js', import.meta.url);
  adapter.searchParams.set('fixture', project);
  const native = new URL('../../plugins/skillcraft/src/opencode/learning.js', import.meta.url);
  const modules = new Map([
    ['@opencode/plugin', `
      const make = (value) => value;
      export const Plugin = { define: (plugin) => plugin };
      export const Skill = { ID: { make }, Name: { make }, Info: { fields: { path: { make } } } };
    `],
    ['@opencode/client', 'export const OpenCode = {};'],
    ['@opencode/client/service', 'export const fallback = () => null; export const Service = {};'],
    ['yaml', 'export const parse = () => ({ name: "skillcraft", description: "Fixture" });'],
    ['./src/opencode/learning.js', `
      // ${adapter.href}
      export * from ${JSON.stringify(native.href)};
      const mock = globalThis[Symbol.for('skillcraft-opencode-capture-fixture')];
      export const { spawnBounded, consumeWithReconnect } = mock;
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
  capture.sessionID = 'session-fixture';
  const location = { directory: project };
  const hooks = new Map();
  const register = async (event, fn) => {
    if (event === 'context' && rejectContext) throw Error('Fixture registration rejected');
    hooks.set(event, fn);
    return { dispose() { hooks.delete(event); } };
  };
  const internal = process.env.SKILLCRAFT_LEARNING_INTERNAL;
  process.env.SKILLCRAFT_LEARNING_INTERNAL = '1';
  try {
    const dispose = await plugin.setup({
      location,
      session: {
        get: async ({ sessionID }) => ({ id: sessionID, location, ...capture.session }), context: async () => capture.messages,
        list: async () => ({ data: [] }), hook: register,
      },
      skill: {
        transform: async (transform) => transform({ get: () => undefined, add: (value) => { capture.skill = value; } }),
        list: async () => ({ data: [skill] }),
      },
      tool: { hook: register },
    });
    capture.dispose = dispose;
    t.after(dispose);
  } finally {
    if (internal === undefined) delete process.env.SKILLCRAFT_LEARNING_INTERNAL;
    else process.env.SKILLCRAFT_LEARNING_INTERNAL = internal;
  }
  capture.event = (type, data) => capture.emit({ type, data: { sessionID: capture.sessionID, ...data } });
  capture.start = (inboxID) => capture.event('session.inbox.delivered', { inboxID });
  capture.hook = (event, input) => hooks.get(event)?.({ sessionID: capture.sessionID, ...input });
  return { capture, enrolled, content };
}

function userTurn(id) {
  return { type: 'user', id, text: id, time: { created: 1 } };
}

function assistantTurn(id, content, finish = 'stop') {
  return { type: 'assistant', id, content, finish, time: { completed: 2 } };
}

const interactiveModel = { kind: 'primary', model: { providerID: 'fixture', id: 'model' }, agent: 'default' };

async function interactiveTurn(capture, id) {
  await capture.hook('prompt', { messageID: id });
  capture.messages = [userTurn(id)];
  await capture.hook('experimental.model.resolve', interactiveModel);
  return interactiveContext(capture, id);
}

async function interactiveContext(capture, id) {
  const system = [];
  await capture.hook('context', { ...interactiveModel, system, messages: [{ role: 'user', id }] });
  return system;
}

test('requires a regular packaged file containing exactly the supported Python minimum', async (t) => {
  const root = await mkdtemp(join(tmpdir(), 'skillcraft-runtime-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const path = join(root, '.env');
  for (const version of ['3.11.0', '3.14.1', '3.14.0\nEXTRA=private', '3.14.0\r', '3.14.0']) {
    await writeFile(path, `SKILLCRAFT_MIN_PYTHON=${version}\n`);
    assert.equal(await packagedPythonMinimum(path), version === '3.14.0' ? version : undefined);
  }
  const alias = join(root, 'alias');
  await symlink(path, alias);
  await assert.rejects(packagedPythonMinimum(alias));
  assert.equal(await packagedPythonMinimum(root), undefined);
});

test('withholds Learning from unsupported Python and advises only a live primary turn', async (t) => {
  const { capture } = await openCaptureFixture(t, { version: '3.13.5 final 0' });
  const system = await interactiveTurn(capture, 'private-fixture');
  assert.deepEqual(capture.pythonCalls.map(({ args, input }) => [args[3], input]), [['-c', undefined]]);
  assert.deepEqual(capture.probeOptions, {
    cwd: '/', stdio: ['ignore', 'pipe', 'ignore'], env: { PATH: '/usr/bin:/bin' },
  });
  assert.equal(system.length, 1);
  assert.equal(capture.skill.name, 'skillcraft');
  assert.match(system[0].text, /Python 3\.14\.0 or newer is required\. Detected Python 3\.13\.5\./);
  assert.doesNotMatch(system[0].text, /private-fixture|skillcraft-opencode-capture/);
  assert.deepEqual(await interactiveTurn(capture, 'follow-up'), []);
  capture.sessionID = 'other-root-session';
  assert.equal((await interactiveTurn(capture, 'separate-session')).length, 1);
});

test('a concurrent title resolution cannot discard the pending primary notice', async (t) => {
  const { capture } = await openCaptureFixture(t, { version: '3.11.18 final 0' });
  await capture.hook('prompt', { messageID: 'first' });
  capture.messages = [userTurn('first')];
  await capture.hook('experimental.model.resolve', interactiveModel);
  await capture.hook('experimental.model.resolve', { ...interactiveModel, kind: 'title' });
  const [notice] = await interactiveContext(capture, 'first');
  assert.match(notice.text, /3\.11\.18/);
  assert.deepEqual(await interactiveContext(capture, 'first'), []);
});

test('retries a failed check on the next prompt and rechecks a replaced Python executable', async (t) => {
  const { capture } = await openCaptureFixture(t, { version: '3.14.0 candidate 1' });
  const probes = () => capture.pythonCalls.filter(({ args }) => args[3] === '-c');
  const first = await interactiveTurn(capture, 'release-candidate');
  assert.match(first[0].text, /Detected Python 3\.14\.0rc1\./);
  assert.deepEqual(probes().map(({ executable }) => executable), [capture.python]);
  capture.version = '3.14.0 final 0';
  assert.deepEqual(await interactiveTurn(capture, 'recovered'), []);
  assert.equal(probes().length, 2);
  assert.equal(capture.pythonCalls.some(({ args }) => args[2] === 'observe'), true);

  capture.version = '3.14.0 candidate 1';
  await writeFile(capture.python, '# Different executable identity\n', { mode: 0o700 });
  const renewed = await interactiveTurn(capture, 'replaced');
  assert.match(renewed[0].text, /Detected Python 3\.14\.0rc1\./);
  assert.equal(probes().length, 3);
  assert.deepEqual(await interactiveContext(capture, 'replaced'), []);
});

test('blocks explicit relative or missing virtual environments without trying PYTHON', async (t) => {
  const { capture } = await openCaptureFixture(t);
  const previous = process.env.PYTHON;
  process.env.PYTHON = capture.python;
  t.after(() => {
    if (previous === undefined) delete process.env.PYTHON;
    else process.env.PYTHON = previous;
  });
  process.env.SKILLCRAFT_VENV = 'relative/venv';
  assert.match((await interactiveTurn(capture, 'relative'))[0].text, /SKILLCRAFT_VENV must be an absolute path/);
  process.env.SKILLCRAFT_VENV = join(capture.python, 'missing');
  assert.match((await interactiveTurn(capture, 'missing'))[0].text, /configured SKILLCRAFT_VENV has no executable Python/);
  assert.deepEqual(capture.pythonCalls, []);
});

test('only resolves a fallback Python from an absolute interpreter or PATH directory', async (t) => {
  const { capture } = await openCaptureFixture(t, { version: '3.13.5 final 0' });
  const overrides = ['PYTHON', 'PATH', 'XDG_DATA_HOME', 'SKILLCRAFT_MIN_PYTHON'];
  const previous = Object.fromEntries(overrides.map((key) => [key, process.env[key]]));
  t.after(() => {
    for (const key of overrides) {
      if (previous[key] === undefined) delete process.env[key];
      else process.env[key] = previous[key];
    }
  });
  delete process.env.SKILLCRAFT_VENV;
  process.env.XDG_DATA_HOME = join(capture.python, 'missing-data');
  process.env.SKILLCRAFT_MIN_PYTHON = '0.0.0';
  process.env.PYTHON = './venv/bin/python';
  process.env.PATH = 'venv/bin';
  assert.match((await interactiveTurn(capture, 'relative-python'))[0].text, /could not be verified/);
  process.env.PYTHON = 'python';
  assert.deepEqual(await interactiveTurn(capture, 'relative-path'), []);
  assert.deepEqual(capture.pythonCalls, []);
  process.env.PATH = join(capture.python, '..');
  const found = await interactiveTurn(capture, 'absolute-path');
  assert.match(found[0].text, /Python 3\.14\.0 or newer is required\. Detected Python 3\.13\.5\./);
  assert.deepEqual(capture.pythonCalls.map(({ executable }) => executable), [capture.python]);
});

test('advises only the admitted unfinished user in the verified root session', async (t) => {
  const { capture } = await openCaptureFixture(t, { version: '3.13.5 final 0' });
  const sessionCases = [
    { parentID: 'parent' },
    { metadata: { skillcraft: true } },
    { location: { directory: '/fixture/other' } },
    { id: 'foreign-session' },
  ];
  for (const [index, session] of sessionCases.entries()) {
    capture.session = session;
    assert.deepEqual(await interactiveTurn(capture, `excluded-${index}`), []);
  }
  capture.session = undefined;
  capture.messages = [userTurn('restored')];
  await capture.hook('experimental.model.resolve', interactiveModel);
  assert.deepEqual(await interactiveContext(capture, 'restored'), []);
  await capture.hook('prompt', { messageID: 'next' });
  capture.messages = [userTurn('next'), { type: 'assistant', id: 'failed', finish: 'error' }, { type: 'synthetic', id: 'control' }];
  await capture.hook('experimental.model.resolve', interactiveModel);
  assert.deepEqual(await interactiveContext(capture, 'next'), []);
  capture.messages = [userTurn('next')];
  await capture.hook('experimental.model.resolve', interactiveModel);
  assert.deepEqual(await interactiveContext(capture, 'different-id'), []);
  await capture.hook('experimental.model.resolve', { ...interactiveModel, kind: 'compaction' });
  assert.deepEqual(await interactiveContext(capture, 'next'), []);
  await capture.hook('experimental.model.resolve', interactiveModel);
  assert.equal((await interactiveContext(capture, 'next')).length, 1);
});

test('keeps chat and skill registration available after a probe timeout or rejected context hook', async (t) => {
  const { capture } = await openCaptureFixture(t, { version: null, rejectContext: true });
  assert.deepEqual(await interactiveTurn(capture, 'timeout'), []);
  assert.equal(capture.skill.name, 'skillcraft');
  assert.equal(capture.pythonCalls.length, 1);
  assert.equal(capture.pythonCalls[0].timeoutMs, 1000);
  assert.equal(capture.pythonCalls[0].input, undefined);
  assert.equal(capture.pythonCalls[0].args[3], '-c');
  capture.dispose();
  assert.deepEqual(await interactiveTurn(capture, 'disposed'), []);
  assert.equal(capture.pythonCalls.length, 1);
});

test('mark user skill attachments separately from assistant reads', async (t) => {
  const { capture } = await openCaptureFixture(t);
  capture.messages = [{ ...userTurn('attached'), skills: [{ id: 'fixture', name: 'fixture' }] }];
  await capture.start('attached');
  capture.messages.push(assistantTurn('answer', []));
  await capture.event('session.execution.succeeded');
  const answer = capture.observed.find(({ role }) => role === 'assistant');
  assert.equal(answer.capture_facts.explicit_selection, true);
});

test('sum native token fields once per assistant step, leaving missing or disputed totals unknown', async (t) => {
  const { capture } = await openCaptureFixture(t);
  const a = { ...assistantTurn('one', [], 'tool-calls'), tokens: { input: 10, output: 4, cache: { read: 3, write: 0 } } };
  const b = { ...assistantTurn('final', []), tokens: { input: 15, output: 5, cache: { read: 8, write: 0 } } };
  capture.messages = [userTurn('sum')];
  await capture.start('sum');
  capture.messages.push(a, b);
  await capture.event('session.execution.succeeded');
  const answer = capture.observed.find(({ role }) => role === 'assistant');
  const expected = { input_tokens: 25, output_tokens: 9, cache_read_tokens: 11, cache_write_tokens: 0 };
  assert.deepEqual(answer.capture_facts.journal.usage, expected);
  const { turnUsage } = await import('../../plugins/skillcraft/src/opencode/learning.js');
  assert.deepEqual(turnUsage([a, a, b]), expected);
  assert.deepEqual(turnUsage([a, { ...b, tokens: { input: 15, output: -1 } }]), { input_tokens: 25 });
  assert.equal(turnUsage([a, { ...a, tokens: b.tokens }, b]), undefined);
  assert.equal(turnUsage([a, { ...b, tokens: undefined }]), undefined);
  assert.equal(turnUsage([]), undefined);
});

for (const scenario of ['projection error', 'native conflict', 'different tool', 'different message',
  'late hook error', 'early hook error', 'matching hooks', 'projection only', 'projection-only conflict',
  'mismatched explicit call ID', 'ambiguous explicit call ID']) {
  test(`reconciles OpenCode skill attribution with ${scenario}`, async (t) => {
    const { capture, enrolled, content } = await openCaptureFixture(t);
    const user = userTurn('skill-user');
    const toolMessage = assistantTurn('tool-message', [], 'tool-calls');
    capture.messages = [user];
    await capture.start(user.id);
    capture.messages = [user, toolMessage];
    const call = { id: 'native-part', messageID: toolMessage.id, input: { id: 'fixture' }, tool: 'skill' };
    const completed = { ...call, status: 'completed', result: { content } };
    if (!['projection only', 'projection-only conflict'].includes(scenario)) {
      await capture.hook('execute.before', call);
      if (scenario === 'early hook error') await capture.hook('execute.after', { ...call, status: 'error' });
      await capture.hook('execute.after', completed);
      if (scenario === 'late hook error') await capture.hook('execute.after', { ...call, status: 'error' });
    }
    const part = {
      type: 'tool', id: call.id,
      name: scenario === 'different tool' ? 'read' : 'skill',
      state: { status: 'completed', input: call.input, content },
    };
    if (scenario === 'mismatched explicit call ID') part.callID = 'other-call';
    if (scenario === 'ambiguous explicit call ID') part.callID = call.id;
    const failed = { ...part, state: { status: 'error', input: call.input, error: 'failed' } };
    const conflicting = ['native conflict', 'projection-only conflict'].includes(scenario);
    if (scenario !== 'different message') {
      toolMessage.content = scenario === 'projection error' ? [failed]
        : conflicting ? [part, failed] : [part];
      if (scenario === 'ambiguous explicit call ID') toolMessage.content.push({ ...part, id: 'other-part' });
    }
    const final = assistantTurn('final', scenario === 'different message' ? [part] : []);
    capture.messages = [user, toolMessage, final];
    await capture.event('session.execution.succeeded');
    const result = capture.observed.find(({ role }) => role === 'assistant');
    const valid = ['matching hooks', 'projection only'].includes(scenario);
    assert.equal(result.capture_facts.explicit_selection, undefined);
    assert.deepEqual(result.capture_facts.journal.reads ?? [], scenario === 'matching hooks'
      ? [{ ...enrolled, id: call.id }] : []);
    assert.deepEqual(result.loaded, valid ? [enrolled] : []);
    assert.deepEqual(result.capture_facts.journal.exclude_candidates ?? [], valid ? [] : [{ path: enrolled.path }]);
  });
}

test('records read hooks in native part order and uses the projected ID for each journal receipt', async (t) => {
  const { capture, enrolled, content } = await openCaptureFixture(t);
  const user = userTurn('skill-user');
  capture.messages = [user];
  await capture.start(user.id);
  const message = assistantTurn('tool-message', [], 'tool-calls');
  capture.messages.push(message);
  const call = (id) => ({ id, messageID: message.id, input: { id: 'fixture' }, tool: 'skill' });
  for (const id of ['second-call', 'missing', 'first']) {
    await capture.hook('execute.before', call(id));
    await capture.hook('execute.after', { ...call(id), status: 'completed', result: { content } });
  }
  message.content = ['first', 'second'].map((id) => ({
    type: 'tool', id, ...(id === 'second' ? { callID: 'second-call' } : {}), name: 'skill',
    state: { status: 'completed', input: call(id).input, content },
  }));
  capture.messages.push(assistantTurn('final', []));
  await capture.event('session.execution.succeeded');
  const result = capture.observed.find(({ role }) => role === 'assistant');
  assert.deepEqual(result.capture_facts.journal.reads.map(({ id }) => id), ['first', 'second']);
  assert.deepEqual(result.loaded, [enrolled]);
});

test('reports the creation time only for a newly created live root session', async (t) => {
  const { capture, enrolled } = await openCaptureFixture(t);
  const now = 1796824800000;
  for (const kind of ['new', 'decoded', 'queued', 'creation-replayed', 'start-replayed', 'finish-replayed', 'missing',
    'revert', 'prior', 'fork', 'creation-mismatch']) {
    capture.sessionID = `session-${kind}`;
    const time = (ms) => kind === 'decoded' ? { _tag: 'Utc', epochMilliseconds: ms } : ms;
    capture.session = {
      time: { created: time(now - Number(kind === 'creation-mismatch')) },
      ...(kind === 'fork' ? { fork: { sessionID: 'parent' } } : {}),
    };
    const user = { ...userTurn(`user-${kind}`), time: { created: time(now + 30) } };
    const final = {
      ...assistantTurn(`answer-${kind}`, [{ type: 'text', text: 'Answer' }]),
      time: { created: time(now + 31), completed: time(now + 40) },
    };
    const emit = (type, time, data, live = true) => capture.emit({
      type, id: `${type}-${kind}`, created: now + time,
      durable: { aggregateID: capture.sessionID, seq: time, version: 1 },
      data: { sessionID: capture.sessionID, ...data },
    }, undefined, live);
    capture.messages = [];
    if (kind !== 'missing') {
      await emit('session.created', 0, {
        location: { directory: dirname(enrolled.path) },
      }, kind !== 'creation-replayed');
    }
    if (kind === 'revert') await emit('session.revert.committed', 12);
    if (kind === 'prior') {
      capture.messages = [{ ...userTurn('prior'), time: { created: now + 1 } },
        { ...assistantTurn('prior-answer', []), time: { completed: now + 2 } }];
    }
    capture.messages.push(user);
    await emit('session.inbox.enqueued', 30, { inboxID: user.id, item: { type: 'user' } }, kind !== 'start-replayed');
    capture.messages.push(final);
    if (kind === 'queued') capture.messages.push({ ...userTurn('queued-next'), time: { created: now + 42 } });
    await emit('session.execution.succeeded', 41, {}, kind !== 'finish-replayed');
    const observed = capture.observed.filter(({ session }) => session === capture.sessionID);
    const started = observed.find(({ role, turn }) => role === 'user' && turn === user.id);
    const answer = observed.find(({ role, turn }) => role === 'assistant' && turn === user.id);
    assert.ok(started && answer, kind);
    assert.equal(started.capture_facts?.journal.fresh_session_ms, undefined, kind);
    assert.equal(answer.capture_facts.journal.fresh_session_ms,
      ['new', 'decoded', 'queued'].includes(kind) ? now : undefined, kind);
  }
});

test('an excluded cancelled turn closes once and leaves the queued turn unassociated', async (t) => {
  const { capture, enrolled, content } = await openCaptureFixture(t);
  capture.receipt = (input) => input.role === 'abandoned'
      && input.capture_facts.journal.exclude_candidates?.some(({ path }) => path === enrolled.path)
    ? { status: 'rejected', reason: 'excluded' } : { status: 'inserted' };
  const cancelled = userTurn('cancelled');
  capture.messages = [cancelled];
  await capture.start(cancelled.id);
  const toolMessage = assistantTurn('tool-message', [], 'tool-calls');
  capture.messages.push(toolMessage);
  const call = { id: 'native-part', messageID: toolMessage.id, input: { id: 'fixture' }, tool: 'skill' };
  await capture.hook('execute.before', call);
  await capture.hook('execute.after', { ...call, status: 'completed', result: { content } });
  toolMessage.content = [{ type: 'tool', id: call.id, name: call.tool,
    state: { status: 'error', input: call.input, error: 'failed' } }];
  capture.messages.push({ type: 'assistant', id: 'failed', finish: 'error' });
  await capture.event('session.execution.interrupted');
  await capture.event('session.execution.interrupted');
  const queued = userTurn('queued');
  capture.messages.push(queued, assistantTurn('answer', []));
  await capture.event('session.execution.succeeded');
  assert.deepEqual(capture.observed.map(({ turn, role, target_turn }) => [turn, role, target_turn]), [
    ['cancelled', 'user', undefined], ['cancelled', 'user', undefined], ['cancelled', 'abandoned', undefined],
    ['queued', 'user', undefined], ['queued', 'assistant', undefined],
  ]);
  const abandoned = capture.observed.find(({ role }) => role === 'abandoned');
  assert.deepEqual(abandoned.capture_facts.journal.exclude_candidates, [{ path: enrolled.path }]);
  assert.equal(abandoned.capture_facts.journal.reads, undefined);
  assert.deepEqual(abandoned.loaded, []);
});

for (const aborted of [false, true]) {
  test(`recheck exclusions without a cached read on ${aborted ? 'cancellation' : 'restart'}`, async (t) => {
    const { capture, enrolled, content } = await openCaptureFixture(t);
    const cursor = userTurn('saved');
    const pending = userTurn('pending');
    capture.receipt = (input) => input.opencode_cursor ? { status: 'ok', cursor: cursor.id, pending: pending.id }
      : input.capture_facts?.journal?.exclude_candidates?.length
        ? { status: 'rejected', reason: 'excluded' } : { status: 'inserted' };
    const tool = assistantTurn('tool-message', [
      { type: 'tool', id: 'read-1', name: 'skill', state: { status: 'completed', input: { id: 'fixture' }, content } },
    ], 'tool-calls');
    capture.messages = [cursor, assistantTurn('answer', []), pending, tool];
    capture.messages.push(aborted ? { type: 'assistant', id: 'error', finish: 'error' } : assistantTurn('done', []));
    await capture.event(aborted ? 'session.execution.interrupted' : 'session.execution.succeeded');
    const payload = capture.observed.find((entry) => entry.turn === pending.id && entry.role !== 'user');
    assert.equal(payload.role, aborted ? 'abandoned' : 'assistant');
    assert.deepEqual(payload.loaded, []);
    assert.deepEqual(payload.capture_facts.journal.exclude_candidates, [{ path: enrolled.path }]);
    assert.equal(payload.capture_facts.journal.reads, undefined);
  });
}

for (const final of [true, false]) {
  test(`a durable excluded user receipt closes a ${final ? 'completed' : 'pending'} turn after reconnect`, async (t) => {
    const { capture } = await openCaptureFixture(t);
    const cursor = userTurn('saved');
    const skipped = userTurn('skipped');
    capture.receipt = (input) => input.opencode_cursor ? { status: 'ok', cursor: cursor.id }
      : input.turn === skipped.id ? { status: 'rejected', reason: 'excluded' } : { status: 'inserted' };
    capture.messages = [cursor, assistantTurn('saved-answer', []), skipped];
    if (final) capture.messages.push(assistantTurn('skipped-answer', []));
    if (final) await capture.event('session.execution.succeeded');
    else {
      await capture.start(skipped.id);
      capture.messages.push({ type: 'assistant', id: 'cancelled-answer', finish: 'error' });
      await capture.event('session.execution.interrupted');
    }
    const queued = userTurn('queued');
    capture.messages.push(queued, assistantTurn('answer', []));
    await capture.event('session.execution.succeeded');
    assert.deepEqual(capture.observed.map(({ turn, role }) => [turn, role]), [
      ['skipped', 'user'], ['queued', 'user'], ['queued', 'assistant'],
    ]);
    assert.equal(capture.observed.find(({ turn }) => turn === queued.id).target_turn, undefined);
  });
}

test('gates OpenCode bootstrap on a confirmed new turn and scopes ordinary capture', async () => {
  const adapter = await readFile(new URL('../../plugins/skillcraft/opencode.js', import.meta.url), 'utf8');
  assert.match(adapter, /confirmedNewUserTurn\(projection\.messages, state\.cursor, event\.data\.inboxID\)/);
  assert.match(adapter, /if \(phase === 'start'\)[\s\S]*?confirmedNewUserTurn/);
  assert.match(adapter, /input\.kind !== 'primary' \|\| !resolvedModelArgument\(input\.model\)/);
  assert.match(adapter, /'native-inventory', project, 'opencode'\]/);
  assert.match(adapter, /if \(resolvedModel\) args\.push\('--model', resolvedModel\)/);
  assert.match(adapter, /if \(!hasModel && lateModel\) await maybeBootstrap/);
  assert.match(adapter, /const model = modelsByTurn\.get\([^\n]+\n\s*await maybeBootstrap\(sessionID, userID, model\)/);
  assert.match(adapter, /'inventory', project/);
  assert.match(adapter, /scope_root: scopeRoot/);
  assert.doesNotMatch(adapter, /--include-home/);
});

test('skips an already captured cancelled turn and reconciles the following completed turn', async () => {
  const messages = [
    { type: 'user', id: 'cancelled' },
    { type: 'user', id: 'next' },
    { type: 'assistant', id: 'answer', time: { completed: 1 }, finish: 'stop', content: [] },
  ];
  const state = {
    cursor: undefined,
    pendingSeen: new Set(['cancelled/pending']),
    completed: new Set(),
    abandoned: new Map([['cancelled', true]]),
  };
  const observed = [];
  await reconcileProjection(messages, state, async (turn) => {
    observed.push(turn.user.id);
    return true;
  });
  assert.deepEqual(observed, ['next']);
  assert.equal(state.pendingSeen.size, 0);
  assert.equal(state.cursor, 'next');
});

test('validates the private same-process service registration before contacting OpenCode', async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), 'skillcraft-service-'));
  t.after(() => rm(fixture, { recursive: true, force: true }));
  const path = join(fixture, 'service.json');
  const local = { url: 'http://127.0.0.1:4141', pid: 123, password: 'fixture-only' };
  await writeFile(path, JSON.stringify(local), { mode: 0o600 });
  assert.deepEqual(await localServiceEndpoint(path, 123), {
    url: local.url, auth: { type: 'basic', username: 'opencode', password: local.password },
  });
  assert.equal(await localServiceEndpoint(path, 321), null);
  for (const url of ['http://192.0.2.1:4141', 'http://user@127.0.0.1:4141', 'http://127.0.0.1:4141/prefix']) {
    await writeFile(path, JSON.stringify({ ...local, url }));
    assert.equal(await localServiceEndpoint(path, 123), null);
  }
  await writeFile(path, JSON.stringify(local));
  const alias = join(fixture, 'alias.json');
  await symlink(path, alias);
  await assert.rejects(localServiceEndpoint(alias, 123), { code: 'ELOOP' });
  await chmod(path, 0o644);
  assert.equal(await localServiceEndpoint(path, 123), null);
});

test('enrolls Home using its own model from the same server and active official Git package', async (t) => {
  const directory = '/fixture/home';
  const location = { directory };
  const project = { directory: `${directory}/project` };
  const skillPath = '/fixture/packages/skillcraft/SKILL.md';
  const skill = { id: 'skillcraft', path: skillPath };
  const model = { providerID: 'openai', id: 'home-model' };
  const plugin = {
    id: 'skillcraft',
    state: { status: 'active' },
    source: { type: 'package', target: 'github:pnpwin/skillcraft#main::path:plugins/skillcraft' },
  };
  const makeClient = ({
    pid = 123, pluginsAt = location, plugins = [plugin], skillsAt = location, skills = [skill], modelAt = location,
  } = {}) => ({
    server: { info: t.mock.fn(async () => ({ pid })) },
    plugin: { list: t.mock.fn(async () => ({ location: pluginsAt, data: plugins })) },
    skill: { list: t.mock.fn(async () => ({ location: skillsAt, data: skills })) },
    model: { default: t.mock.fn(async () => ({ location: modelAt, data: model })) },
  });
  const signal = new AbortController().signal;
  const lifecycleClient = makeClient();
  assert.equal(await homeSkillcraftPackage(lifecycleClient, directory, 123, skillPath, signal), plugin.source.target);
  assert.equal(lifecycleClient.model.default.mock.callCount(), 0);
  assert.equal(await homeSkillcraftPackage(lifecycleClient, directory, 123, '/project/SKILL.md', signal), null);
  const client = makeClient();
  assert.deepEqual(await homeLearningModel(client, directory, 123, skillPath, signal), model);
  assert.deepEqual(client.plugin.list.mock.calls[0].arguments, [{ location }, { signal }]);
  assert.deepEqual(client.skill.list.mock.calls[0].arguments, [{ location }, { signal }]);
  assert.deepEqual(client.model.default.mock.calls[0].arguments, [{ location }, { signal }]);
  const otherServer = makeClient({ pid: 321 });
  assert.equal(await homeLearningModel(otherServer, directory, 123, skillPath, signal), null);
  assert.equal(otherServer.plugin.list.mock.callCount(), 0);
  const projectOnly = { id: 'opencode', source: { type: 'builtin' }, state: { status: 'active' } };
  for (const options of [
    { pluginsAt: project },
    { plugins: [projectOnly] },
    { plugins: [{ ...plugin, state: { status: 'failed' } }] },
    { plugins: [{ ...plugin, source: { type: 'local', path: '/fixture/plugin' } }] },
    { plugins: [{ ...plugin, source: { type: 'package', target: 'github:someone/skillcraft#main' } }] },
    { plugins: [plugin, plugin] },
    { skillsAt: project },
    { skills: [] },
    { skills: [{ ...skill, path: `${project.directory}/skillcraft/SKILL.md` }] },
  ]) {
    const invalid = makeClient(options);
    assert.equal(await homeLearningModel(invalid, directory, 123, skillPath, signal), null);
    assert.equal(invalid.model.default.mock.callCount(), 0);
  }
  assert.equal(await homeLearningModel(makeClient({ modelAt: project }), directory, 123, skillPath, signal), null);
});

test('learns from native OpenCode execution and inbox events without a legacy status event', () => {
  const sessionID = 'test-session';
  const events = [
    { type: 'session.inbox.enqueued', data: { sessionID, inboxID: 'test-inbox', item: { type: 'user' } } },
    { type: 'session.inbox.delivered', data: { sessionID, inboxID: 'test-inbox' } },
    { type: 'session.execution.succeeded', data: { sessionID } },
    { type: 'session.execution.failed', data: { sessionID } },
    { type: 'session.execution.interrupted', data: { sessionID } },
  ];
  assert.deepEqual(events.filter(({ type }) => learningEventTypes.includes(type)).map(learningEventPhase),
    ['start', 'start', 'finish', 'abandon', 'abandon']);
  assert.equal(learningEventPhase({ type: 'session.inbox.enqueued', data: { item: { type: 'synthetic' } } }), null);
});

test('a delayed inbox event still anchors the cursor before its own completed turn', () => {
  const messages = [
    { type: 'user', id: 'earlier' },
    { type: 'assistant', id: 'earlier-answer', finish: 'stop', time: { completed: 1 } },
    { type: 'user', id: 'inbox-turn' },
    { type: 'assistant', id: 'fast-answer', finish: 'stop', time: { completed: 2 } },
    { type: 'user', id: 'later' },
  ];
  assert.equal(initialCursor(messages, true, 'inbox-turn'), 'earlier');
  assert.equal(initialCursor(messages, true, 'later'), 'inbox-turn');
  assert.equal(confirmedNewUserTurn(messages, 'earlier', 'inbox-turn'), 'inbox-turn');
  assert.equal(confirmedNewUserTurn(messages, 'inbox-turn', 'inbox-turn'), null);
  assert.equal(confirmedNewUserTurn(messages, 'earlier', 'unknown'), null);
  assert.equal(confirmedNewUserTurn(messages.slice(0, -1), 'earlier'), null);
  assert.equal(confirmedNewUserTurn(messages, 'earlier'), 'later');
});

test('a late inventory cannot become the baseline of a completed turn', async () => {
  const user = { type: 'user', id: 'turn' };
  const answer = { type: 'assistant', id: 'reply', finish: 'stop', time: { completed: 1 } };
  const versions = [{ path: '/fixture/skill/SKILL.md' }];
  const { promise, resolve } = Promise.withResolvers();
  let messages = [user];
  const inventory = inventoryBeforeCompletion(promise, async () => messages, { userID: user.id });
  messages = [user, answer];
  resolve(versions);
  assert.equal(await inventory, null);
  assert.equal(await inventoryBeforeCompletion(versions, async () => [user], { userID: user.id }), versions);
  assert.equal(await inventoryBeforeCompletion(versions, async () => [], { userID: user.id, pendingAfter: null }), versions);
  assert.equal(await inventoryBeforeCompletion(versions, async () => [user, answer], { pendingAfter: null }), null);
});

test('retains legacy busy and idle compatibility', () => {
  const status = (type) => ({ type: 'session.status', data: { status: { type } } });
  assert.equal(learningEventPhase(status('busy')), 'start');
  assert.equal(learningEventPhase(status('idle')), 'finish');
  assert.equal(learningEventPhase(status('retry')), null);
  assert.equal(learningEventPhase({ type: 'session.idle' }), 'finish');
});

test('counts distinct successful completed model messages, including successful retries', () => {
  assert.equal(completedModelSteps([
    { type: 'assistant', id: 'one', time: { completed: 1 }, finish: 'tool-calls', content: [] },
    { type: 'assistant', id: 'two', time: { completed: 2 }, finish: 'stop', content: [] },
    { type: 'assistant', id: 'two', time: { completed: 2 }, finish: 'stop', content: [] },
    { type: 'assistant', id: 'failed', time: { completed: 3 }, finish: 'stop', error: { name: 'ProviderError' } },
    { type: 'assistant', id: 'retry', time: { completed: 4 }, finish: 'stop', metadata: { retry: true } },
    { type: 'assistant', id: 'attempt', time: { completed: 5 }, finish: 'stop', metadata: { attempt: 2 } },
    { type: 'assistant', id: 'streaming-only', finish: 'stop' },
    { type: 'user', id: 'prompt', text: 'ignored' },
    { type: 'assistant', id: 'error-finish', time: { completed: 6 }, finish: 'error' },
    { type: 'assistant', id: 'filtered', time: { completed: 7 }, finish: 'content-filter' },
  ]), 4);
  assert.equal(completedModelSteps([]), 0);
});

test('captures minimal OpenCode tool outcomes once per native call ID', () => {
  assert.deepEqual(completedToolEvents([
    { type: 'assistant', id: 'assistant-1', content: [
      { type: 'tool', id: 'call-1', name: 'bash', state: { status: 'completed', output: 'private output' } },
      { type: 'tool', id: 'call-1', name: 'bash', state: { status: 'completed' } },
      { type: 'tool', id: 'call-2', name: 'read', state: { status: 'error', error: 'private error' } },
      { type: 'tool', name: 'unknown', state: { status: 'running' } },
      { type: 'tool', name: 'no-native-id', state: { status: 'completed' } },
    ] },
    { type: 'assistant', id: 'assistant-2', content: [
      { type: 'tool', id: 'call-3', name: 'mcp', state: { status: 'running' } },
      { type: 'tool', id: 'call-3', name: 'mcp', state: { status: 'completed' } },
      { type: 'tool', id: 'call-4', name: 'mcp', state: { status: 'running' } },
    ] },
  ]), [
    { id: 'call-1', tool: 'bash', status: 'ok', completed: true },
    { id: 'call-2', tool: 'read', status: 'error', completed: true },
    { id: 'call-3', tool: 'mcp', status: 'ok', completed: true },
    { id: 'call-4', tool: 'mcp', status: 'unknown', completed: false },
  ]);
});

test('merges partial native tool results and preserves the 129th error', () => {
  const part = (id, name, state) => ({ type: 'tool', id, name, state });
  const calls = Array.from({ length: 128 }, (_, id) => part(String(id), 'mcp', { status: 'completed' }));
  calls.push(part('last', 'read', { status: 'running', input: { filePath: 'fixture/SKILL.md' } }),
    part('last', undefined, { status: 'error' }));
  const events = completedToolEvents([{ type: 'assistant', content: calls }], '/project');
  assert.equal(events.length, 129);
  assert.deepEqual(events.at(-1), {
    id: 'last', tool: 'read', status: 'error', completed: true, target: ['/project/fixture/SKILL.md'],
  });
  const conflictingOwners = [
    { type: 'assistant', id: 'one', content: [calls.at(-2)] },
    { type: 'assistant', id: 'two', content: [calls.at(-1)] },
  ];
  assert.equal(completedToolEvents(conflictingOwners, '/project')[0].countable, false);
  const conflict = part('last', 'read', { status: 'completed' });
  const fragments = [calls.at(-2), conflict, calls.at(-1), conflict];
  for (const order of [fragments, [...fragments].reverse()]) {
    assert.deepEqual(completedToolEvents([{ type: 'assistant', content: order }], '/project'), [
      { id: 'last', tool: 'tool', status: 'unknown', completed: true, countable: false, native_conflict: true },
    ]);
  }
});

const user = (id) => ({ type: 'user', id });
const answer = (id, error) => ({ type: 'assistant', id, finish: 'stop', time: { completed: 1 }, error, content: [] });

test('resumes from an exact persisted cursor, pending turn, or new admission only', () => {
  const messages = [user('history'), answer('old'), user('live'), answer('new')];
  for (const [receipt, options, expected, recovered] of [
    [{ status: 'ok', cursor: 'history' }, {}, 'history', true],
    [{ status: 'ok', cursor: 'removed', pending: 'live' }, {}, 'history', true],
    [{ status: 'ok', cursor: 'removed' }, { admittedID: 'live' }, 'history', false],
    [{ status: 'ok', cursor: 'removed' }, {}, 'live', false],
    [{ status: 'rejected' }, {}, 'live', false],
  ]) {
    assert.deepEqual(projectionAnchor(messages, receipt, options), { cursor: expected, recovered });
  }
});

test('retrying a rejected turn does not replay or rewind a later acknowledged turn', async () => {
  const messages = [user('first'), answer('1'), user('second'), answer('2')];
  const state = { cursor: undefined, completed: new Set(), pendingSeen: new Set(), abandoned: new Map() };
  const observations = [];
  await reconcileProjection(messages, state, async ({ user }) => {
    observations.push(user.id);
    if (user.id === 'first') throw new Error('one failed delivery');
    return true;
  });
  assert.equal(state.cursor, 'second');
  await reconcileProjection(messages, state, async ({ user }) => {
    observations.push(user.id);
    return true;
  });
  assert.deepEqual(observations, ['first', 'second', 'first']);
  assert.equal(state.cursor, 'second');
  assert.equal(state.retry.size, 0);
});

test('requires a separate acknowledgement for an abandoned turn and skips it as a feedback target', async () => {
  const messages = [user('cancelled'), answer('cancelled-reply', { name: 'Interrupted' }),
    user('next'), answer('next-reply')];
  const state = { cursor: undefined, completed: new Set(), pendingSeen: new Set(['cancelled/pending']), abandoned: new Map() };
  const observations = [];
  await reconcileProjection(messages, state, async (turn) => {
    observations.push([turn.user.id, turn.abandoned, turn.targetTurn]);
    return turn.user.id !== 'cancelled';
  });
  assert.deepEqual(observations, [['cancelled', true, undefined], ['next', false, undefined]]);
  assert.equal(state.abandoned.has('cancelled'), false);
  state.abandoned.set('cancelled', false);
  const updated = [user('cancelled'), answer('late-stop'), ...messages.slice(2)];
  await reconcileProjection(updated, state, async (turn) => {
    assert.equal(turn.abandoned, true);
    return true;
  });
  assert.equal(state.abandoned.get('cancelled'), true);
  assert.equal(state.cursor, 'next');
});

test('pins read evidence to the exact snapshot verified while the tool was active', async (t) => {
  const directory = await mkdtemp(join(tmpdir(), 'skillcraft-read-receipt-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const path = join(await realpath(directory), 'SKILL.md');
  const version = (body, snapshot_hash) => ({ path, hash: createHash('sha256').update(body).digest('hex'), snapshot_hash });
  const original = 'Original full source\n';
  const changed = 'Changed full source\n';
  const v1 = version(original, 'snapshot-one');
  const v2 = version(changed, 'snapshot-two');
  const read = {
    tool: 'read', id: 'read-1', status: 'completed', input: { filePath: join(directory, 'SKILL.md') },
    result: { content: [{ type: 'text', text: original }] },
  };
  await writeFile(path, original);
  const proof = await confirmedSkillRead(read, directory, [], [v1], [v1]);
  assert.deepEqual(proof, [{ ...v1, id: read.id }]);
  assert.deepEqual(await confirmedSkillRead(read, directory, [], [v1], [{ ...v1, snapshot_hash: undefined }]), []);
  assert.deepEqual(await confirmedSkillRead(read, directory, [], [v1], [v2]), []);
  await writeFile(path, changed);
  assert.deepEqual(proof, [{ ...v1, id: read.id }]);
  assert.deepEqual(await confirmedSkillRead(read, directory, [], [v1], [v1]), []);
  assert.deepEqual(await confirmedSkillRead(read, directory, [], [v2], [v2]), []);
});
