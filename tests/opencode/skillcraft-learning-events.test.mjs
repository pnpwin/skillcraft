import assert from 'node:assert/strict';
import { chmod, mkdtemp, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { completedModelSteps, completedToolEvents, confirmedNewUserTurn, homeLearningModel, homeSkillcraftPackage, initialCursor, inventoryBeforeCompletion, learningEventPhase, learningEventTypes, localServiceEndpoint, reconcileProjection } from '../../plugins/skillcraft/src/opencode/learning.js';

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
