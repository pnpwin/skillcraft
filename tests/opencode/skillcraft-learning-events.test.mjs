import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { completedModelSteps, completedToolEvents, initialCursor, learningEventPhase, learningEventTypes } from '../../plugins/skillcraft/src/opencode/learning.js';

test('gates OpenCode bootstrap on a confirmed new turn and scopes ordinary capture', async () => {
  const adapter = await readFile(new URL('../../plugins/skillcraft/opencode.js', import.meta.url), 'utf8');
  assert.match(adapter, /confirmedNewUserTurn\(projection\.messages, state, event\)/);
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
