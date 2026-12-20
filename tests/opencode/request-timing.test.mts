import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, readFile, realpath, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import {
  Events, RequestTiming, type SessionLogItem, type SessionMessageInfo,
} from '../../plugins/skillcraft/skills/skillcraft/scripts/opencode-runner/src/events.ts';

function logEvent(type: string, seq: number, data: object): SessionLogItem {
  return {
    type, id: `event-${seq}`, created: 1700000000000 + seq,
    durable: { aggregateID: 'root', version: 1, seq }, data,
  } as SessionLogItem;
}

test('records monotonic boundaries and preserves the first terminal outcome', () => {
  for (const outcome of ['completed', 'error', 'cancelled', 'timeout'] as const) {
    const request = new RequestTiming();
    request.finish('error');
    assert.equal(request.report(), null);
    const before = Number(process.hrtime.bigint() / 1000000n);
    request.start();
    request.finish(outcome);
    const after = Number(process.hrtime.bigint() / 1000000n);
    request.finish('error');
    const report = request.report()!;
    assert.equal(report.outcome, outcome);
    assert.equal(report.clock, 'monotonic');
    assert.equal(report.timer, 'node_hrtime');
    assert.ok(report.start_ms >= before && report.end_ms! >= report.start_ms && report.end_ms! <= after);
    assert.equal(report.first_text_ms, null);
    assert.equal(report.last_text_ms, null);
    assert.equal(report.fragments_ms, null);
  }
});

test('uses native retry attempts and 429 for this session without timing durable text reads', () => {
  const request = new RequestTiming();
  request.start();
  for (const [seq, attempt] of [[1, 1], [2, 2], [3, 2]]) {
    request.observe(logEvent('session.retry.scheduled', seq, {
      sessionID: 'root', assistantMessageID: 'assistant', attempt, error: { status: 503 },
    }), 'root');
  }
  request.observe(logEvent('session.execution.failed', 4, {
    sessionID: 'child', error: { status: 429 },
  }), 'root');
  request.observe(logEvent('session.text.ended', 5, {
    sessionID: 'root', assistantMessageID: 'assistant', ordinal: 1, text: 'synthetic',
  }), 'root');
  assert.equal(request.report()?.retries, 2);
  assert.equal(request.report()?.throttled, null);
  assert.equal(request.report()?.first_text_ms, null);
  request.observe(logEvent('session.execution.failed', 6, {
    sessionID: 'root', error: { status: 429 },
  }), 'root');
  assert.equal(request.report()?.throttled, true);
});

test('a disputed duplicate step cost stays unknown without adding tokens twice', () => {
  const events = new Events();
  const tokens = { input: 1, output: 2, reasoning: 0, cache: { read: 0, write: 0 } };
  const step = { sessionID: 'root', assistantMessageID: 'answer', tokens, finish: 'stop' };
  events.accept(logEvent('session.step.ended', 1, { ...step, cost: 0.125 }));
  events.accept(logEvent('session.step.ended', 2, { ...step, cost: 0.25 }));
  assert.equal(events.executor?.cost, null);
  assert.equal(events.executor?.total_tokens, 3);
  assert.equal(events.executor?.records, 1);
});

const recordedTokens = { input: 17, output: 6, reasoning: 1, cache: { read: 3, write: 2 } };

function stepEvent(seq: number, tokens: typeof recordedTokens, assistantMessageID = 'answer') {
  return logEvent('session.step.ended', seq, {
    sessionID: 'root', assistantMessageID, tokens, cost: 0.125, finish: 'stop',
  });
}

function projectedStep(tokens: typeof recordedTokens, id = 'answer'): SessionMessageInfo {
  return {
    id, type: 'assistant', time: { created: 1, completed: 2 }, agent: 'example',
    model: { providerID: 'example', id: 'example/model' }, content: [], finish: 'stop',
    tokens, cost: 0.125,
  };
}

test('conflicting log events invalidate only disputed token counters across later steps', () => {
  const events = new Events();
  events.accept(stepEvent(1, recordedTokens));
  events.accept(stepEvent(2, { ...recordedTokens, input: 88, cache: { read: 7, write: 2 } }));
  events.accept(stepEvent(3, recordedTokens, 'next'));
  assert.deepEqual(events.executor, {
    tokens: { input: null, output: 12, reasoning: 2, cache: { read: null, write: 4 } },
    total_tokens: null, cost: 0.25, records: 2,
  });
});

for (const fromLogFirst of [true, false]) {
  test(`reconciles ${fromLogFirst ? 'log then projection' : 'projection then log'} with a disputed output count`, () => {
    const events = new Events();
    const projection = projectedStep({ ...recordedTokens, output: 99 });
    if (fromLogFirst) events.accept(stepEvent(1, recordedTokens));
    events.reconcile([projection], 'root');
    if (!fromLogFirst) events.accept(stepEvent(1, recordedTokens));
    events.accept(stepEvent(2, recordedTokens, 'next'));
    events.reconcile([projection, projectedStep(recordedTokens, 'next')], 'root');
    assert.deepEqual(events.executor, {
      tokens: { input: 34, output: null, reasoning: 2, cache: { read: 6, write: 4 } },
      total_tokens: null, cost: 0.25, records: 2,
    });
  });
}

test('identical logs and projections preserve a known total without double counting', () => {
  const events = new Events();
  events.reconcile([projectedStep(recordedTokens)], 'root');
  events.accept(stepEvent(1, recordedTokens));
  events.accept(stepEvent(2, recordedTokens));
  events.reconcile([projectedStep(recordedTokens)], 'root');
  assert.deepEqual(events.executor, {
    tokens: recordedTokens, total_tokens: 29, cost: 0.125, records: 1,
  });
});

test('the runner writes request timing after a synthetic native prompt and terminal log', async (t) => {
  const runner = fileURLToPath(new URL('../../plugins/skillcraft/skills/skillcraft/scripts/opencode-runner/', import.meta.url));
  const root = await realpath(await mkdtemp(join(tmpdir(), 'opencode-request-timing-')));
  t.after(() => rm(root, { force: true, recursive: true }));
  const output = join(root, 'output');
  const sessionID = 'session-fixture';
  const model = { providerID: 'example', id: 'example/model' };
  const user = { id: 'prompt-fixture', type: 'user', time: { created: 1 }, text: 'synthetic prompt' };
  const paths = Object.fromEntries([
    '/api/session', '/api/skill', '/api/session/{sessionID}/prompt',
    '/api/experimental/session/{sessionID}/log', '/api/experimental/job',
  ].map((endpoint) => [endpoint, {}]));
  const session = { id: sessionID, location: { directory: root }, time: { created: 1 } };
  const request = join(root, 'request.json');
  await writeFile(request, JSON.stringify({
    schema_version: 1, directory: root, output, prompt: user.text, model,
    agent: 'example', timeout_seconds: 10, mode: 'quality', permissions: [], run_id: 'fixture',
  }));
  const unknown: string[] = [];
  const seen: string[] = [];
  const responses: Record<string, unknown> = {
    '/api/info': { version: '2.2.7' },
    '/openapi.json': { paths },
    '/api/skill': { data: [{ id: 'opencode', path: '/builtin/opencode/SKILL.md', content: 'Built-in', autoinvoke: true }] },
    '/api/plugin': { data: [{ id: 'builtin', source: { type: 'builtin' }, state: { status: 'active' } }] },
    '/api/config': [],
    '/api/session': { data: session },
    [`/api/session/${sessionID}/prompt`]: { data: { id: user.id } },
    [`/api/session/${sessionID}/inbox`]: { data: [] },
    [`/api/session/${sessionID}/permission`]: { data: [] },
    [`/api/session/${sessionID}/form`]: { data: [] },
    [`/api/session/${sessionID}/message`]: {
      data: [user, projectedStep({ ...recordedTokens, output: 99 })], cursor: {},
    },
    [`/api/experimental/session/${sessionID}/instructions/entries`]: { data: [] },
    '/api/experimental/job': { data: [] },
  };
  const log = `/api/experimental/session/${sessionID}/log`;
  const prompt = `/api/session/${sessionID}/prompt`;
  const server = createServer((req, res) => {
    const url = new URL(req.url!, 'http://localhost');
    const endpoint = url.pathname;
    seen.push(endpoint);
    if (endpoint === `/api/session/${sessionID}` && req.method === 'PATCH') {
      res.writeHead(204);
      res.end();
      return;
    }
    if (endpoint === log) {
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      res.end([
        logEvent('session.step.ended', 1, {
          sessionID, assistantMessageID: 'answer', tokens: recordedTokens, cost: 0.125, finish: 'stop',
        }),
        logEvent('session.execution.succeeded', 2, { sessionID }),
      ].map((item) => `data: ${JSON.stringify(item)}\n\n`).join(''));
      return;
    }
    if (!(endpoint in responses)) unknown.push(endpoint);
    res.writeHead(endpoint in responses ? 200 : 404, { 'content-type': 'application/json' });
    res.end(JSON.stringify(responses[endpoint] ?? {}));
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => { server.closeAllConnections(); server.close(); });
  const address = server.address();
  assert.ok(address && typeof address === 'object');
  const env = { ...process.env, HOME: root, XDG_STATE_HOME: root,
    SKILLCRAFT_SERVER: `http://127.0.0.1:${address.port}`, SKILLCRAFT_HEADERS: '{}' };
  await promisify(execFile)(process.execPath, [
    join(runner, 'node_modules/tsx/dist/cli.mjs'), join(runner, 'src/main.ts'), request,
  ], { env, timeout: 15000 }).catch(async (error) => {
    const result = await readFile(join(output, 'run.json'), 'utf8').catch(() => error.message);
    assert.fail(JSON.stringify({ unknown, seen, result }));
  });
  assert.ok(seen.indexOf(prompt) >= 0 && seen.indexOf(log) > seen.indexOf(prompt));
  const timing = JSON.parse(await readFile(join(output, 'timing.json'), 'utf8'));
  assert.equal(timing.request.outcome, 'completed');
  assert.equal(timing.request.clock, 'monotonic');
  assert.ok(timing.request.end_ms >= timing.request.start_ms);
  assert.equal(timing.request.fragments_ms, null);
  assert.equal(timing.request.provider, undefined);
  assert.equal(timing.request.model, undefined);
  const usage = JSON.parse(await readFile(join(output, 'usage.json'), 'utf8'));
  const expected = {
    tokens: { ...recordedTokens, output: null }, total_tokens: null, cost: 0.125, records: 1,
  };
  assert.deepEqual(usage.root_executor, expected);
  assert.deepEqual(usage.executor, expected);
  assert.deepEqual(unknown, []);

  const gatedRequest = JSON.parse(await readFile(request, 'utf8'));
  const direct = ['--import', join(runner, 'node_modules/tsx/dist/loader.mjs'), join(runner, 'src/main.ts'), request];
  for (const [scenario, reply] of [['granted', '+'], ['denied', '-'], ['closed', '']] as const) {
    await t.test(scenario, async (t) => {
      seen.length = 0;
      const output = join(root, scenario);
      await writeFile(request, JSON.stringify({ ...gatedRequest, output, timeout_seconds: 2 }));
      const child = spawn(process.execPath, [...direct, '--learning-dispatch-fd=3'],
        { env, timeout: 15000, stdio: ['ignore', 'ignore', 'pipe', 'pipe'] });
      t.after(() => child.kill());
      const exited = once(child, 'close');
      const channel = child.stdio[3];
      assert.ok(channel && 'write' in channel && 'end' in channel);
      const [signal] = await once(channel, 'data', { signal: AbortSignal.timeout(10000) });
      assert.equal(signal.toString('ascii'), '?\n');
      if (reply === '+') await delay(2100);
      assert.equal(seen.includes(prompt), false);
      const grantedAt = Number(process.hrtime.bigint() / 1000000n);
      if (reply) channel.write(reply);
      else channel.end();
      const [code] = await exited;
      assert.equal(code, reply === '+' ? 0 : 1, await readFile(join(output, 'run.json'), 'utf8'));
      assert.equal(seen.filter((endpoint) => endpoint === prompt).length, reply === '+' ? 1 : 0);
      const report = JSON.parse(await readFile(join(output, 'timing.json'), 'utf8')).request;
      if (reply === '+') assert.ok(report.start_ms >= grantedAt);
      else {
        assert.equal(report, null);
        for (const artifact of ['response.txt', 'usage.json']) {
          await assert.rejects(readFile(join(output, artifact)), { code: 'ENOENT' });
        }
      }
    });
  }
  await t.test('rejects a malformed CLI before connecting', async () => {
    seen.length = 0;
    for (const flags of [['--learning-dispach-fd=3'], ['--learning-dispatch-fd=2'],
      ['--learning-dispatch-fd=3', '--learning-dispatch-fd=3'], ['--learning-dispatch-fd=2147483647']]) {
      await assert.rejects(promisify(execFile)(process.execPath, [...direct, ...flags], { env, timeout: 15000 }),
        { code: 2 });
      assert.deepEqual(seen, []);
    }
  });
});
