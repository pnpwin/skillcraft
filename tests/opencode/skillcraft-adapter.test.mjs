import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdir, mkdtemp, readFile, realpath, rm, symlink, unlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { completedToolEvents, consumeWithReconnect, initialCursor, messageText, nativeCommandEvidence, pendingBeforeToolUse, reconcileProjection, selectTurn, spawnBounded, turnsAfter, verifiedSkills } from '../../plugins/skillcraft/src/opencode/learning.js';
import tui from '../../plugins/skillcraft/src/opencode/tui.js';
import gui from '../../plugins/skillcraft/src/opencode/gui-experimental.cjs';

test('OpenCode clients show the Learning quota notice once within their stored scope', async () => {
  for (const [entry, surface] of [[tui, 'terminal'], [gui.default, 'desktop']]) {
    const state = { shown: false };
    const notices = [];
    const storage = () => [state, (mutate) => mutate(state)];
    const toast = { show: (notice) => notices.push(notice) };
    const ctx = { storage: { store: storage, memory: storage }, ui: { toast }, toast };
    await entry.setup(ctx);
    await entry.setup(ctx);
    assert.equal(notices.length, 1, surface);
    assert.match(notices[0].message ?? notices[0].description, /A\/B is off by default.*model quota/, surface);
  }
});

test('failed stop does not complete a turn or become a feedback target during reconciliation', async () => {
  const messages = [
    { id: 'u1', type: 'user', text: 'first' },
    { id: 'tool1', type: 'assistant', time: { completed: 1 }, finish: 'tool-calls', content: [] },
    { id: 'bad', type: 'assistant', time: { completed: 2 }, finish: 'stop', error: { type: 'provider', message: 'failed' }, content: [{ type: 'text', text: 'partial' }] },
    { id: 'u2', type: 'user', text: 'next' },
    { id: 'a2', type: 'assistant', time: { completed: 3 }, finish: 'stop', metadata: { attempt: 2 }, content: [{ type: 'text', text: 'recovered' }] },
  ];
  assert.equal(messageText(messages[2]), '');
  const turns = turnsAfter(messages, undefined);
  assert.deepEqual(turns.map(t => [t.user.id, t.final?.id, t.targetTurn]), [['u1', undefined, undefined], ['u2', 'a2', undefined]]);
  const state = { cursor: undefined, completed: new Set(), pendingSeen: new Set() };
  const captured = [];
  await reconcileProjection(messages, state, async turn => { captured.push([turn.user.id, turn.final?.id]); return true; });
  await reconcileProjection(messages, state, async turn => { captured.push([turn.user.id, turn.final?.id]); return true; });
  assert.deepEqual(captured, [['u1', undefined], ['u2', 'a2']]);
});

test('a newer failed assistant supersedes a persisted successful-looking stop', () => {
  const messages = [
    { id: 'u1', type: 'user', text: 'first' },
    { id: 'old', type: 'assistant', time: { completed: 1 }, finish: 'stop', content: [] },
    { id: 'bad', type: 'assistant', time: { completed: 2 }, finish: 'error', error: { type: 'provider', message: 'failed' }, content: [] },
    { id: 'u2', type: 'user', text: 'next' },
  ];
  const turns = turnsAfter(messages, undefined);
  assert.equal(turns[0].final, null);
  assert.equal(turns[1].targetTurn, undefined);
  assert.equal(selectTurn(messages).targetTurn, undefined);
});

test('a newer unfinished assistant delays completion until its own final answer', () => {
  const user = { id: 'u1', type: 'user', text: 'first' };
  const old = { id: 'old', type: 'assistant', time: { completed: 1 }, finish: 'stop', content: [] };
  const current = { id: 'current', type: 'assistant', time: {}, content: [] };
  assert.equal(selectTurn([user, old, current]).final, null);
  const finished = { ...current, time: { completed: 2 }, finish: 'stop' };
  assert.equal(selectTurn([user, old, finished]).final.id, 'current');
});

test('keeps cursor and adjacent feedback semantics across several pending turns', () => {
  const messages = [
    { id: 'u0', type: 'user', text: 'first' },
    { id: 'a0', type: 'assistant', time: { completed: 1 }, finish: 'stop', content: [] },
    ...Array.from({ length: 100 }, (_, index) => ({ id: `u${index + 1}`, type: 'user', text: 'pending' })),
  ];
  const turns = turnsAfter(messages, 'u0');
  assert.equal(turns.length, 100);
  assert.equal(turns[0].targetTurn, 'u0');
  assert.ok(turns.slice(1).every((turn) => turn.targetTurn === undefined && turn.final === null));
  assert.equal(selectTurn(messages).targetTurn, undefined);
  assert.deepEqual(turnsAfter(messages, 'missing'), []);
});

test('selects only the latest completed turn and targets the prior pair key', () => {
  const messages = [
    { id: 'u1', type: 'user', text: 'first' },
    { id: 'a1', type: 'assistant', time: { completed: 1 }, finish: 'stop', content: [{ type: 'text', text: 'answer 1' }] },
    { id: 'u2', type: 'user', text: 'confirmed' },
    { id: 's2', type: 'skill', skill: 'demo', text: 'skill body' },
    { id: 'child', type: 'synthetic', payload: { text: 'ignore' } },
    { id: 'a2-tool', type: 'assistant', time: { completed: 2 }, finish: 'tool-calls', content: [] },
    { id: 'a2', type: 'assistant', time: { completed: 3 }, finish: 'stop', content: [{ type: 'text', text: ' final answer ' }] },
  ];
  const selected = selectTurn(messages);
  assert.equal(selected.user.id, 'u2');
  assert.equal(selected.final.id, 'a2');
  assert.equal(selected.targetTurn, 'u1');
  assert.deepEqual(selected.segment.map((message) => message.id), ['u2', 's2', 'child', 'a2-tool']);
  assert.equal(messageText(selected.final), 'final answer');
});

test('records a persisted user message even when no assistant response completed', () => {
  const selected = selectTurn([
    { id: 'prior-user', type: 'user', text: 'prior' },
    { id: 'prior-answer', type: 'assistant', time: { completed: 1 }, finish: 'stop', content: [] },
    { id: 'u', type: 'user', text: 'prompt' },
    { id: 'a', type: 'assistant', time: { completed: 1 }, finish: 'tool-calls', content: [] },
  ]);
  assert.equal(selected.user.id, 'u');
  assert.equal(selected.final, null);
  assert.equal(selected.targetTurn, 'prior-user');
  assert.equal(messageText(selected.user), 'prompt');
});

test('does not target an older completed turn across an interrupted user turn', () => {
  const selected = selectTurn([
    { id: 'uA', type: 'user', text: 'A' },
    { id: 'aA', type: 'assistant', time: { completed: 1 }, finish: 'stop', content: [] },
    { id: 'uB', type: 'user', text: 'B' },
    { id: 'toolB', type: 'assistant', time: { completed: 2 }, finish: 'tool-calls', content: [] },
    { id: 'uC', type: 'user', text: 'C' },
    { id: 'aC', type: 'assistant', time: { completed: 3 }, finish: 'stop', content: [] },
  ]);
  assert.equal(selected.user.id, 'uC');
  assert.equal(selected.targetTurn, undefined);
});

test('does not carry a skill attachment across an interrupted turn boundary', () => {
  const selected = selectTurn([
    { id: 'u1', type: 'user', text: 'first' },
    { id: 'skill1', type: 'skill', skill: 'demo', text: 'skill body' },
    { id: 'interrupt1', type: 'assistant', time: { completed: 1 }, finish: 'tool-calls', content: [] },
    { id: 'u2', type: 'user', text: 'second' },
    { id: 'a2', type: 'assistant', time: { completed: 2 }, finish: 'stop', content: [] },
  ]);
  assert.equal(selected.user.id, 'u2');
  assert.deepEqual(selected.segment.map((message) => message.id), ['u2']);
});

test('artifact baseline considers tools only from the current unfinished turn', () => {
  const prior = { id: 'u1', type: 'user', text: 'previous task' };
  const oldTool = { id: 'a1', type: 'assistant', content: [
    { type: 'tool', id: 'old-call', name: 'shell', state: { status: 'completed' } },
  ] };
  const current = { id: 'u2', type: 'user', text: 'current task' };
  const tool = { id: 'a2', type: 'assistant', content: [
    { type: 'tool', id: 'new-call', name: 'shell', state: { status: 'running' } },
  ] };
  assert.equal(pendingBeforeToolUse(selectTurn([prior, oldTool, current])), true);
  assert.equal(pendingBeforeToolUse(selectTurn([prior, oldTool, current, tool])), false);
  const toolWithoutId = { ...tool, content: [{ type: 'tool', name: 'shell' }] };
  assert.equal(pendingBeforeToolUse(selectTurn([current, toolWithoutId])), false);
  assert.equal(pendingBeforeToolUse(selectTurn([current, {
    id: 'a3', type: 'assistant', time: { completed: 1 }, finish: 'stop', content: [],
  }])), false);
});

test('native bash evidence requires a completed result with native exit and ordered times', () => {
  const project = '/workspace/project';
  const bash = {
    type: 'assistant',
    content: [{
      type: 'tool', id: 'part-1', callID: 'call-1', tool: 'bash',
      state: {
        status: 'completed', input: { command: ['git', 'status'] }, output: 'clean',
        metadata: { exitCode: 0 }, time: { start: 100, end: 125 },
      },
    }],
  };
  assert.deepEqual(nativeCommandEvidence([bash], project), [{
    id: 'part-1', evidence: {
      command: ['git', 'status'], output: 'clean', exit_code: 0, start: 100, end: 125, cwd: project, cwd_explicit: false,
    },
  }]);
  assert.deepEqual(completedToolEvents([bash], project), [{
    id: 'part-1', tool: 'bash', status: 'ok', completed: true,
    native_command: {
      command: ['git', 'status'], output: 'clean', exit_code: 0,
      start: 100, end: 125, cwd: project, cwd_explicit: false,
    },
  }]);
  const legacy = structuredClone(bash);
  legacy.content[0].state.metadata = { exit: 2 };
  legacy.content[0].state.input = { command: 'git status', workdir: 'nested' };
  assert.deepEqual(nativeCommandEvidence([legacy], project), [{
    id: 'part-1', evidence: {
      command: 'git status', output: 'clean', exit_code: 2, start: 100, end: 125, cwd: '/workspace/project/nested',
      cwd_explicit: true,
    },
  }]);

  const nonzeroOutput = structuredClone(bash);
  nonzeroOutput.content[0].state.output = 'x'.repeat(513);
  assert.equal(nativeCommandEvidence([nonzeroOutput], project)[0].evidence.output.length, 512);
  for (const mutate of [
    (part) => { part.state.status = 'running'; },
    (part) => { delete part.state.metadata.exitCode; },
    (part) => { part.state.metadata.exitCode = '0'; },
    (part) => { part.state.time.end = part.state.time.start; },
    (part) => { part.state.input.workdir = ''; },
  ]) {
    const invalid = structuredClone(bash);
    mutate(invalid.content[0]);
    assert.deepEqual(nativeCommandEvidence([invalid], project), []);
  }
  const unsupported = structuredClone(bash);
  delete unsupported.content[0].state.metadata;
  assert.deepEqual(nativeCommandEvidence([unsupported], project), []);
  assert.deepEqual(completedToolEvents([unsupported]), [
    { id: 'part-1', tool: 'bash', status: 'ok', completed: true },
  ]);
  assert.deepEqual(completedToolEvents([unsupported], project), completedToolEvents([unsupported]));
  assert.deepEqual(nativeCommandEvidence([bash], 'relative/project'), []);
});

test('native bash evidence preserves ordered failed and successful calls, rejecting overlap and conflicts', () => {
  const project = '/workspace/project';
  const bash = (id, command, start, end, exitCode, workdir) => ({
    type: 'assistant', content: [{ type: 'tool', id, tool: 'bash', state: {
      status: 'completed', input: { command, ...(workdir ? { workdir } : {}) },
      output: `${command} output`, metadata: { exitCode }, time: { start, end },
    } }],
  });
  const ordered = [
    bash('python-call', 'python -c "import missing_package"', 100, 110, 1, 'python-work'),
    bash('jq-call', 'jq . file.json', 120, 130, 0),
  ];
  assert.deepEqual(nativeCommandEvidence(ordered, project), [
    { id: 'python-call', evidence: {
      command: 'python -c "import missing_package"', output: 'python -c "import missing_package" output',
      exit_code: 1, start: 100, end: 110, cwd: '/workspace/project/python-work', cwd_explicit: true,
    } },
    { id: 'jq-call', evidence: {
      command: 'jq . file.json', output: 'jq . file.json output',
      exit_code: 0, start: 120, end: 130, cwd: project, cwd_explicit: false,
    } },
  ]);
  assert.deepEqual(completedToolEvents(ordered, project), [
    { id: 'python-call', tool: 'bash', status: 'ok', completed: true, native_command: {
      command: 'python -c "import missing_package"', output: 'python -c "import missing_package" output',
      exit_code: 1, start: 100, end: 110, cwd: '/workspace/project/python-work', cwd_explicit: true,
    } },
    { id: 'jq-call', tool: 'bash', status: 'ok', completed: true, native_command: {
      command: 'jq . file.json', output: 'jq . file.json output', exit_code: 0,
      start: 120, end: 130, cwd: project, cwd_explicit: false,
    } },
  ]);

  const overlapping = [ordered[0], bash('jq-call', 'jq . file.json', 105, 130, 0)];
  assert.deepEqual(nativeCommandEvidence(overlapping, project), []);
  assert.ok(completedToolEvents(overlapping, project)
    .every((event) => !Object.hasOwn(event, 'native_command')));
  const unordered = [ordered[1], ordered[0]];
  assert.deepEqual(nativeCommandEvidence(unordered, project), []);

  const duplicate = bash('duplicate', 'first', 100, 110, 0);
  const conflict = structuredClone(duplicate);
  conflict.content[0].state.output = 'different';
  assert.deepEqual(nativeCommandEvidence([duplicate, conflict], project), []);
  assert.equal(nativeCommandEvidence([duplicate, structuredClone(duplicate)], project)[0].evidence.command, 'first');
});

test('OpenCode shell parts use saved content, exit, and ran/completed metadata per stable id', () => {
  const project = '/workspace/project';
  const shellPart = (id, command, start, end, exit, content, workdir) => ({
    type: 'assistant', content: [{
      type: 'tool', id, name: 'shell', time: { created: start - 1, ran: start, completed: end },
      state: {
        status: 'completed', input: { command, ...(workdir ? { workdir } : {}) },
        content: [{ type: 'text', text: content }], metadata: { exit },
      },
    }],
  });
  const python = shellPart('python-call', 'python3 -c "fail"', 100, 110, 1, 'synthetic diagnostic', 'python-work');
  const irrelevant = { type: 'assistant', content: [{
    type: 'tool', id: 'read-call', name: 'read', state: { status: 'completed', input: { filePath: 'evals/a.json' } },
  }] };
  const jq = shellPart('jq-call', 'jq . evals/a.json > outputs/a.json', 120, 130, 0, 'written');
  const segment = [python, irrelevant, jq];
  assert.deepEqual(completedToolEvents(segment, project), [
    { id: 'python-call', tool: 'shell', status: 'ok', completed: true, native_command: {
      command: 'python3 -c "fail"', output: 'synthetic diagnostic', exit_code: 1,
      start: 100, end: 110, cwd: '/workspace/project/python-work', cwd_explicit: true,
    } },
    { id: 'read-call', tool: 'read', status: 'ok', completed: true, target: ['/workspace/project/evals/a.json'] },
    { id: 'jq-call', tool: 'shell', status: 'ok', completed: true, native_command: {
      command: 'jq . evals/a.json > outputs/a.json', output: 'written', exit_code: 0,
      start: 120, end: 130, cwd: project, cwd_explicit: false,
    } },
  ]);

  const overlap = [python, irrelevant, shellPart('jq-call', 'jq . evals/a.json > outputs/a.json', 105, 130, 0, 'written')];
  assert.ok(completedToolEvents(overlap, project).every((event) => !Object.hasOwn(event, 'native_command')));
  const missingToolID = structuredClone(irrelevant);
  delete missingToolID.content[0].id;
  assert.deepEqual(nativeCommandEvidence([python, missingToolID, jq], project), []);
  assert.ok(completedToolEvents([python, missingToolID, jq], project)
    .every((event) => !Object.hasOwn(event, 'native_command')));
  const conflict = structuredClone(jq);
  conflict.content[0].state.content[0].text = 'conflicting output';
  assert.deepEqual(nativeCommandEvidence([python, conflict, jq], project), []);
});

test('tool evidence includes native calls persisted on the final assistant message', () => {
  const project = '/workspace/project';
  const finalMessage = {
    type: 'assistant', id: 'final-message', time: { completed: 140 }, finish: 'stop',
    content: [{
      type: 'tool', id: 'final-jq-call', name: 'shell', time: { ran: 120, completed: 130 },
      state: {
        status: 'completed', input: { command: 'jq . input.json > output.json' },
        content: [{ type: 'text', text: 'written' }], metadata: { exit: 0 },
      },
    }],
  };
  const selected = {
    user: { type: 'user', id: 'user', text: 'write output' },
    final: finalMessage,
    segment: [{ type: 'user', id: 'user', text: 'write output' }],
  };
  assert.equal(selected.segment.includes(selected.final), false);
  assert.deepEqual(completedToolEvents([...selected.segment, selected.final], project), [{
    id: 'final-jq-call', tool: 'shell', status: 'ok', completed: true,
    native_command: {
      command: 'jq . input.json > output.json', output: 'written', exit_code: 0,
      start: 120, end: 130, cwd: project, cwd_explicit: false,
    },
  }]);
});

test('preserves bounded native inspection output and identifies truncation', () => {
  for (const [size, alreadyTruncated, expectedTruncation] of [
    [554, false, false], [554, true, true], [8192, false, false], [8193, false, true],
  ]) {
    const [entry] = nativeCommandEvidence([{ type: 'assistant', content: [{
      type: 'tool', id: 'inspection', tool: 'shell', state: {
        status: 'completed', input: { command: 'python3 -I -B learning.py verify-artifact' },
        output: 'a'.repeat(size), metadata: { exit: 0, truncated: alreadyTruncated },
        time: { start: 100, end: 110 },
      },
    }] }], '/workspace/project');
    assert.equal(entry.evidence.output, 'a'.repeat(Math.min(size, 8192)));
    assert.equal(entry.evidence.output_truncated, expectedTruncation);
  }
});

test('OpenCode snapshot preflight respects the cursor set when attaching to an existing chat', () => {
  const prior = { id: 'existing', type: 'user', text: 'already pending when the plugin attached' };
  const attachedCursor = initialCursor([prior]);
  assert.equal(pendingBeforeToolUse(turnsAfter([prior], attachedCursor).at(-1)), false);
  const recent = { id: 'new', type: 'user', text: 'new work' };
  for (const messages of [[prior], [prior, recent]]) {
    const promptCursor = initialCursor(messages, false, recent.id);
    assert.equal(promptCursor, 'existing');
    assert.equal(pendingBeforeToolUse(turnsAfter([prior, recent], promptCursor).at(-1)), true);
  }
});

test('reconciliation includes an interrupted unseen user before a later completed turn', () => {
  const messages = [
    { id: 'uA', type: 'user', text: 'A' },
    { id: 'aA', type: 'assistant', time: { completed: 1 }, finish: 'stop', content: [] },
    { id: 'uB', type: 'user', text: 'B' },
    { id: 'toolB', type: 'assistant', time: { completed: 2 }, finish: 'tool-calls', content: [] },
    { id: 'uC', type: 'user', text: 'C' },
    { id: 'aC', type: 'assistant', time: { completed: 3 }, finish: 'stop', content: [] },
  ];
  const unseen = turnsAfter(messages, 'uA');
  assert.deepEqual(unseen.map((turn) => [turn.user.id, turn.final?.id]), [['uB', undefined], ['uC', 'aC']]);
  assert.equal(unseen[1].targetTurn, undefined);
});

test('reconnect reconciliation recovers every completed turn whose idle event was lost', async () => {
  const controller = new AbortController();
  let projection = [
    { id: 'uA', type: 'user', text: 'A' },
    { id: 'aA', type: 'assistant', time: { completed: 1 }, finish: 'stop', content: [] },
  ];
  let state;
  let connections = 0;
  const recovered = [];
  await consumeWithReconnect((signal) => ({
    async *[Symbol.asyncIterator]() {
      connections += 1;
      if (connections === 1) {
        yield 'disconnect';
        projection = [
          ...projection,
          { id: 'uB', type: 'user', text: 'B' },
          { id: 'aB', type: 'assistant', time: { completed: 2 }, finish: 'stop', content: [] },
          { id: 'uC', type: 'user', text: 'C' },
          { id: 'aC', type: 'assistant', time: { completed: 3 }, finish: 'stop', content: [] },
        ];
        throw new Error('event stream disconnected before idle events');
      }
      signal.aborted || controller.abort();
    },
  }), async () => {}, controller.signal, {
    baseDelayMs: 1,
    maxDelayMs: 2,
    onConnected: async () => {
      if (!state) state = { cursor: initialCursor(projection), completed: new Set(), pendingSeen: new Set() };
      else await reconcileProjection(projection, state, async (turn) => {
        recovered.push(turn.user.id);
        return true;
      });
    },
  });
  assert.deepEqual(recovered, ['uB', 'uC']);
  assert.equal(state.cursor, 'uC');
});

test('binds exact raw and wrapped native skill projections to current source and saved inventory', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'skillcraft-opencode-'));
  try {
    const file = join(directory, 'SKILL.md');
    const source = '---\nname: demo\n---\n# Demo\nExact body\n';
    const body = '# Demo\nExact body\n';
    await writeFile(file, source);
    const hash = createHash('sha256').update(await readFile(file)).digest('hex');
    const snapshotHash = 'snapshot-at-turn-start';
    const entry = { id: 'demo', name: 'demo', path: file, content: body };
    const inventory = [{ path: file, hash, snapshot_hash: snapshotHash }];
    const expected = [
      { path: file, hash, snapshot_hash: snapshotHash },
    ];
    assert.deepEqual(await verifiedSkills([{ type: 'skill', skill: 'demo', text: body }], [entry], inventory), expected);

    const base = directory;
    const wrapped = `<skill_content name="demo">\n# Skill: demo\n\n# Demo\nExact body\n\nBase directory for this skill: ${base}\nRelative paths in this skill (e.g., scripts/, reference/) are relative to this base directory.\nNote: file list is sampled.\n\n<skill_files>\n\n</skill_files>\n</skill_content>`;
    const userProjection = { type: 'user', skills: [{ id: 'demo', name: 'demo', text: wrapped }] };
    const toolProjection = {
      type: 'assistant',
      content: [{ type: 'tool', name: 'skill', executed: true, state: {
        status: 'completed', input: { id: 'demo' }, content: [{ type: 'text', text: wrapped }],
      } }],
    };
    assert.deepEqual(await verifiedSkills([userProjection], [entry], inventory), expected);
    assert.deepEqual(await verifiedSkills([toolProjection], [entry], inventory), expected);
    assert.deepEqual(await verifiedSkills([userProjection, toolProjection], [entry], inventory), expected, 'duplicate native projections produce one attribution');
    assert.deepEqual(await verifiedSkills([{ ...userProjection, skills: [{ ...userProjection.skills[0], text: wrapped.replace('Exact body', 'tampered') }] }], [entry], inventory), []);
    assert.deepEqual(await verifiedSkills([{ ...userProjection, skills: [{ ...userProjection.skills[0], id: 'file:///demo' }] }], [entry], inventory), []);
    assert.deepEqual(await verifiedSkills([{ ...toolProjection, content: [{ ...toolProjection.content[0], executed: false }] }], [entry], inventory), expected, 'completed durable tool output remains evidence when executed is false');
    assert.deepEqual(await verifiedSkills([{ ...toolProjection, content: [{ ...toolProjection.content[0], state: { ...toolProjection.content[0].state, status: 'error' } }] }], [entry], inventory), []);
    assert.deepEqual(await verifiedSkills([{ type: 'assistant', content: [{ type: 'text', text: wrapped }] }], [entry], inventory), [], 'assistant prose is not native tool evidence');
    assert.deepEqual(await verifiedSkills([{ type: 'skill', skill: 'demo', text: 'changed body' }], [entry], inventory), []);
    assert.deepEqual(await verifiedSkills([{ type: 'skill', skill: 'demo', text: body }], [entry], [{ ...inventory[0], hash: 'changed' }]), []);
    assert.deepEqual(await verifiedSkills([{ type: 'skill', skill: 'demo', text: body }], [entry, entry], inventory), [], 'ambiguous catalog identities are rejected');
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});

test('matches native skill aliases only to enrolled linked targets', async (t) => {
  const directory = await mkdtemp(join(tmpdir(), 'skillcraft-opencode-linked-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const target = join(directory, 'target');
  const other = join(directory, 'other');
  const alias = join(directory, 'alias');
  const content = 'Exact skill instructions\n';
  for (const root of [target, other]) {
    await mkdir(root);
    await writeFile(join(root, 'SKILL.md'), content);
  }
  await symlink(target, alias, 'dir');
  const path = await realpath(join(target, 'SKILL.md'));
  const evidence = { path, hash: createHash('sha256').update(content).digest('hex'), snapshot_hash: 'version' };
  const catalog = [{ id: 'demo', path: join(alias, 'SKILL.md'), content }];
  const segment = [{ type: 'skill', skill: 'demo', text: content }];

  assert.deepEqual(await verifiedSkills(segment, catalog, [evidence]), []);
  const inventory = [{ ...evidence, linked: true }];
  assert.deepEqual(await verifiedSkills(segment, catalog, inventory), [evidence]);
  await unlink(alias);
  await symlink(other, alias, 'dir');
  assert.deepEqual(await verifiedSkills(segment, catalog, inventory), []);
});

test('keeps consuming after a per-event error and reconnects when an iterator ends', async () => {
  const controller = new AbortController();
  const consumed = [];
  let subscriptions = 0;
  await consumeWithReconnect((signal) => ({
    async *[Symbol.asyncIterator]() {
      subscriptions += 1;
      if (subscriptions === 1) {
        yield 'throws';
        yield 'continues';
      } else {
        signal.aborted || controller.abort();
      }
    },
  }), async (event) => {
    consumed.push(event);
    if (event === 'throws') throw new Error('isolated event failure');
  }, controller.signal, { baseDelayMs: 1, maxDelayMs: 2 });
  assert.deepEqual(consumed, ['throws', 'continues']);
  assert.equal(subscriptions, 2);
});

test('starts a lazy stream read before projection reconciliation and buffers its first event', async () => {
  const controller = new AbortController();
  let attached = false;
  let releaseFirst;
  const consumed = [];
  await consumeWithReconnect(() => ({
    [Symbol.asyncIterator]() {
      attached = true;
      let sent = false;
      return {
        next() {
          if (!sent) {
            sent = true;
            return new Promise((resolveNext) => { releaseFirst = resolveNext; });
          }
          return Promise.resolve({ done: true });
        },
        return() { return Promise.resolve({ done: true }); },
      };
    },
  }), async (event) => {
    consumed.push(event);
    controller.abort();
  }, controller.signal, {
    onConnected: async () => {
      assert.equal(attached, true, 'iterator must be active before reading the durable projection');
      await new Promise((resolveTick) => setTimeout(resolveTick, 1));
      releaseFirst({ value: 'idle-during-reconcile', done: false });
    },
  });
  assert.deepEqual(consumed, ['idle-during-reconcile']);
});

test('aborts a hung child process within the configured deadline', async () => {
  const started = Date.now();
  const result = await spawnBounded(process.execPath, ['-e', 'setTimeout(() => {}, 5000)'], {
    stdio: ['ignore', 'ignore', 'ignore'],
  }, { timeoutMs: 30 });
  assert.equal(result, null);
  assert.ok(Date.now() - started < 1000, 'subprocess timeout should bound collection latency');
});
