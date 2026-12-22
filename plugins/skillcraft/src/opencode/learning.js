import { createHash } from 'node:crypto';
import { spawn } from 'node:child_process';
import { accessSync, constants, statSync } from 'node:fs';
import { open, readFile, realpath } from 'node:fs/promises';
import { userInfo } from 'node:os';
import { dirname, isAbsolute, relative, resolve, sep } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { isDeepStrictEqual } from 'node:util';

const SKILLCRAFT_GIT_SOURCE = /^github:pnpwin\/skillcraft#(?:main|[0-9a-f]{40})::path:plugins\/skillcraft$/;

export async function packagedPythonMinimum(path) {
  // Only accept the declaration that accompanies this release. The standalone
  // Python runtime enforces the same contract even outside the plugin.
  const supported = '3.14.0';
  const expected = Buffer.from(`SKILLCRAFT_MIN_PYTHON=${supported}\n`);
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const info = await file.stat();
    if (!info.isFile() || info.size !== expected.length) return undefined;
    const data = Buffer.alloc(expected.length + 1);
    const { bytesRead } = await file.read(data);
    return data.subarray(0, bytesRead).equals(expected) ? supported : undefined;
  } finally {
    await file.close();
  }
}

export async function localServiceEndpoint(path, pid) {
  if (!isAbsolute(path) || !process.getuid) return null;
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const info = await file.stat();
    if (!info.isFile() || info.uid !== process.getuid() || (info.mode & 0o077)) return null;
    const bytes = Buffer.alloc(4097);
    const { bytesRead } = await file.read(bytes);
    if (bytesRead >= bytes.length) return null;
    const registration = JSON.parse(bytes.toString('utf8', 0, bytesRead));
    if (registration.pid !== pid || typeof registration.url !== 'string'
        || (registration.password !== undefined && typeof registration.password !== 'string')) return null;
    const url = new URL(registration.url);
    if (url.protocol !== 'http:' || !['127.0.0.1', '[::1]'].includes(url.hostname)
        || url.username || url.password || url.pathname !== '/' || url.search || url.hash) return null;
    return {
      url: url.origin,
      auth: registration.password === undefined
        ? undefined : { type: 'basic', username: 'opencode', password: registration.password },
    };
  } finally {
    await file.close();
  }
}

export async function homeSkillcraftPackage(client, directory, pid, skillPath, signal) {
  const options = { signal };
  // The plugin context is bound to the project even when it receives a Location
  // argument. Use the same native server's HTTP client to inspect Home.
  if ((await client.server.info({}, options)).pid !== pid) return null;
  const input = { location: { directory } };
  let plugins;
  do {
    plugins = await client.plugin.list(input, options);
    if (plugins.location.directory !== directory) return null;
    if (plugins.data.length) break;
    // A new Location can initially return an empty catalog while it loads.
    await delay(150, undefined, options);
  } while (!signal.aborted);
  if (signal.aborted) return null;
  const active = plugins.data.filter((plugin) => plugin.id === 'skillcraft' && plugin.state.status === 'active');
  if (active.length !== 1 || active[0].source.type !== 'package'
      || !SKILLCRAFT_GIT_SOURCE.test(active[0].source.target)) return null;
  const skills = await client.skill.list(input, options);
  if (skills.location.directory !== directory) return null;
  const matches = skills.data.filter((skill) => skill.id === 'skillcraft');
  // The caller runs Python from its own package. Bind it to the package
  // registered in Home so a project override cannot supply those bytes.
  return matches.length === 1 && matches[0].path === skillPath ? active[0].source.target : null;
}

export async function homeLearningModel(client, directory, pid, skillPath, signal) {
  if (!await homeSkillcraftPackage(client, directory, pid, skillPath, signal)) return null;
  const model = await client.model.default({ location: { directory } }, { signal });
  return model.location.directory === directory ? model.data : null;
}

export function startSchedulerLifecycle(script, packageSpec) {
  const candidates = [
    resolve(userInfo().homedir, '.local/share/skillcraft/venv/bin/python'),
    '/opt/homebrew/bin/python3', '/usr/local/bin/python3', '/usr/bin/python3',
  ];
  const python = candidates.find((candidate) => {
    try {
      if (!statSync(candidate).isFile()) return false;
      accessSync(candidate, constants.X_OK);
      return true;
    } catch { return false; }
  });
  if (!python) return;
  const env = { PATH: '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin', SKILLCRAFT_PLUGIN_SPEC: packageSpec };
  for (const key of ['HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME']) {
    if (process.env[key] !== undefined) env[key] = process.env[key];
  }
  const child = spawn(python, ['-I', '-S', '-B', script, 'opencode'], {
    cwd: '/', env, stdio: 'ignore', detached: true,
  });
  child.on('error', () => {});
  child.unref();
}

export const learningEventTypes = [
  'session.inbox.enqueued', 'session.inbox.delivered',
  'session.deleted',
  'session.execution.succeeded', 'session.execution.failed', 'session.execution.interrupted',
  'session.status', 'session.idle',
  'session.text.started', 'session.text.delta', 'session.text.ended',
  'session.retry.scheduled', 'session.step.failed',
];

export function learningEventPhase(event) {
  switch (event.type) {
    case 'session.inbox.enqueued':
      return event.data.item.type === 'user' ? 'start' : null;
    case 'session.inbox.delivered':
      return 'start';
    case 'session.execution.succeeded':
      return 'finish';
    case 'session.execution.failed':
    case 'session.execution.interrupted':
      return 'abandon';
    case 'session.idle':
      return 'finish';
    case 'session.status':
      if (event.data.status.type === 'busy') return 'start';
      if (event.data.status.type === 'idle') return 'finish';
      return null;
    default:
      return null;
  }
}

function successfulAssistant(message) {
  return message.type === 'assistant' && message.time?.completed
    && typeof message.finish === 'string' && !['error', 'content-filter'].includes(message.finish)
    && !message.error && !message.metadata?.error;
}

function finalAssistant(message) {
  return successfulAssistant(message) && message.finish === 'stop';
}

export function completedModelSteps(segment) {
  const ids = new Set();
  for (const message of segment) {
    if (!successfulAssistant(message)) continue;
    if (typeof message.id === 'string' && message.id) ids.add(message.id);
  }
  return ids.size;
}

export function turnUsage(segment) {
  // A projection may contain several deliveries of the same model step.
  // Never report a partial step sum as the cost of the entire turn.
  const steps = new Map();
  for (const message of segment) {
    if (message.type !== 'assistant') continue;
    const { id, tokens, cost } = message;
    if (typeof id !== 'string' || !id || !message.time?.completed) return;
    const step = steps.get(id);
    steps.set(id, {
      tokens: step && !isDeepStrictEqual(step.tokens, tokens) ? null : tokens,
      cost: step && step.cost !== cost ? null : cost,
    });
  }
  if (!steps.size) return;
  const usage = {};
  for (const [field, select] of [
    ['input_tokens', (v) => v.tokens?.input], ['output_tokens', (v) => v.tokens?.output],
    ['cache_read_tokens', (v) => v.tokens?.cache?.read], ['cache_write_tokens', (v) => v.tokens?.cache?.write],
  ]) {
    const values = [...steps.values()].map(select);
    if (!values.every((n) => Number.isSafeInteger(n) && n >= 0)) continue;
    const sum = values.reduce((a, b) => a + b, 0);
    if (Number.isSafeInteger(sum)) usage[field] = sum;
  }
  const costs = [...steps.values()].map(({ cost }) => cost);
  if (costs.every((cost) => Number.isFinite(cost) && cost >= 0)) {
    const total = costs.reduce((sum, cost) => sum + cost, 0);
    if (Number.isFinite(total)) usage.cost_usd = total;
  }
  if (Object.keys(usage).length) return usage;
}

const timingEvidenceLimit = 8192;
const streamEventTypes = new Set([
  'session.text.started', 'session.text.delta', 'session.text.ended',
  'session.retry.scheduled', 'session.step.failed',
]);
const executionOutcomes = {
  'session.execution.succeeded': 'completed',
  'session.execution.failed': 'error',
  'session.execution.interrupted': 'cancelled',
};

function wallTime(value) {
  return Number.isSafeInteger(value) && value > 0;
}

export const deliveryClock = ['darwin', 'linux'].includes(process.platform) ? {
  // Node's hrtime uses the host monotonic clock. Bun's hrtime has a
  // process-local origin, so the User receipt must provide an anchor.
  relative: Boolean(process.versions.bun),
  wall: () => Date.now(),
  now() {
    try {
      return Number(process.hrtime.bigint() / 1000000n);
    } catch {
      return undefined;
    }
  },
} : undefined;

function monotonicTime(value) {
  return Number.isSafeInteger(value) && value >= 0;
}

function textFingerprint(text) {
  return typeof text === 'string' ? createHash('sha256').update(text, 'utf16le').digest('hex') : undefined;
}

export function collectStreamTiming(state, event, arrival) {
  if (!streamEventTypes.has(event.type)) return false;
  if (!state?.timingAdmissions.size || state.streamTiming.size >= timingEvidenceLimit) return true;
  const { assistantMessageID, ordinal, delta, text, attempt, error } = event.data;
  if (typeof assistantMessageID !== 'string' || typeof event.id !== 'string' || !wallTime(event.created)) return true;
  // TTFT uses the native clock. The subscriber stamps delivery independently.
  const sample = {
    type: event.type, messageID: assistantMessageID, ordinal, time: event.created,
    length: typeof delta === 'string' ? delta.length : typeof text === 'string' ? text.length : undefined,
    nonempty: typeof delta === 'string' && delta.trim().length > 0,
    attempt, throttled: error?.status === 429,
  };
  const previous = state.streamTiming.get(event.id);
  if (previous?.conflict) return true;
  const fingerprint = arrival || previous?.arrival ? textFingerprint(delta ?? text) : undefined;
  if (previous) {
    const { arrival: firstArrival, fingerprint: firstFingerprint, deliveryConflict: _conflict, ...original } = previous;
    if (!isDeepStrictEqual(original, sample)) {
      state.streamTiming.set(event.id, { conflict: true, messageID: assistantMessageID, originalID: previous.messageID });
    } else if (firstArrival && firstFingerprint !== fingerprint) {
      previous.deliveryConflict = true;
    }
    return true;
  }
  state.streamTiming.set(event.id, { ...sample, arrival, fingerprint });
  return true;
}

export function admitTurnTiming(state, userID, event, arrival) {
  if (!userID || event.data.inboxID !== userID || typeof event.id !== 'string' || !wallTime(event.created)) return;
  if (event.type !== 'session.inbox.delivered'
      && !(event.type === 'session.inbox.enqueued' && event.data.item?.type === 'user')) return;
  const existing = state.timingAdmissions.get(userID);
  if (existing) {
    if ((existing.id === event.id && (existing.time !== event.created || existing.type !== event.type))
        || (existing.type === event.type && existing.id !== event.id)) {
      existing.arrival = undefined;
    }
    return;
  }
  if (state.timingAdmissions.size >= timingEvidenceLimit
      || state.cursor === userID || state.retry?.has(userID)
      || state.accepted?.has(userID) || state.abandoned?.has(userID) || state.excluded?.has(userID)) return;
  for (const other of state.timingAdmissions.values()) {
    if (other.id === event.id) {
      other.arrival = undefined;
      arrival = undefined;
    }
  }
  state.timingAdmissions.set(userID, { id: event.id, time: event.created, type: event.type, arrival });
}

export function nativeTerminalTiming(state, turns, event, arrival) {
  const outcome = executionOutcomes[event.type];
  if (!outcome || !wallTime(event.created) || typeof event.id !== 'string') return;
  if (state.timingTerminals.has(event.id)) return;
  state.timingTerminals.add(event.id);
  if (state.timingTerminals.size > timingEvidenceLimit) state.timingTerminals.delete(state.timingTerminals.values().next().value);
  if (turns.some(({ user }) => !wallTime(user.time?.created))) return;
  const eligible = turns.filter(({ user }) => user.time.created <= event.created);
  const turn = eligible.at(-1);
  if (!turn) return;
  if (outcome === 'completed') {
    if (!turn.final || !wallTime(turn.final.time?.completed)
        || turn.final.time.completed > event.created
        || eligible.slice(0, -1).some((item) => item.final && !state.completed.has(item.user.id + '/' + item.final.id))) return;
  } else if (turn.final || eligible.filter((item) => !item.final).length !== 1) {
    return;
  }
  const admission = state.timingAdmissions.get(turn.user.id);
  return {
    userID: turn.user.id, end_ms: event.created, outcome,
    live: admission !== undefined && admission.time <= event.created,
    arrival,
    throttled: event.data.error?.status === 429,
  };
}

function completeTextEvents(assistants, samples, start, end, delivery) {
  if (samples.some((sample) => sample.conflict) || !start || !end) return;
  const fragments = [];
  let deliveryConfirmed = Boolean(delivery);
  for (const [messageID, assistant] of assistants) {
    const messageEvents = samples.filter((sample) => sample.messageID === messageID && sample.type.startsWith('session.text.'));
    const parts = assistant.content?.filter((part) => part.type === 'text') ?? [];
    const ordinals = [...new Set(messageEvents.map(({ ordinal }) => ordinal))].sort((a, b) => a - b);
    if (ordinals.length !== parts.length) return;
    // A native text part is complete only if the delivered deltas reconstruct
    // its length between start and end, and the final projection agrees.
    for (const [index, ordinal] of ordinals.entries()) {
      if (!Number.isSafeInteger(ordinal) || ordinal < 0) return;
      const events = messageEvents.filter((sample) => sample.ordinal === ordinal);
      if (events[0]?.type !== 'session.text.started' || events.at(-1)?.type !== 'session.text.ended') return;
      if (events.some((sample, index) => sample.time < start || sample.time > end
          || (index > 0 && sample.time < events[index - 1].time))) return;
      if (typeof parts[index].text !== 'string' || parts[index].text.length !== events.at(-1).length) return;
      const deltas = events.slice(1, -1);
      if (deltas.some((sample) => sample.type !== 'session.text.delta' || sample.length === undefined)
          || deltas.reduce((sum, sample) => sum + sample.length, 0) !== events.at(-1).length) return;
      if (deliveryConfirmed) {
        const text = parts[index].text;
        let offset = 0;
        deliveryConfirmed = events.every(({ arrival, deliveryConflict }, index) => !deliveryConflict
          && arrival?.scope === delivery.scope && arrival.ms >= delivery.start_ms && arrival.ms <= delivery.end_ms
          && (index === 0 || arrival.ms >= events[index - 1].arrival.ms))
          && events.at(-1).fingerprint === textFingerprint(text)
          && deltas.every((sample) => {
            const start = offset;
            offset += sample.length;
            return sample.fingerprint === textFingerprint(text.slice(start, offset));
          });
      }
      for (const sample of deltas) if (sample.nonempty) fragments.push(sample);
    }
  }
  const times = fragments.map(({ time }) => time);
  if (times.length && times.every((time, index) => index === 0 || time >= times[index - 1])) {
    const arrivals = deliveryConfirmed ? fragments.map(({ arrival }) => arrival.ms) : [];
    if (arrivals.length && arrivals.every((ms, index) => index === 0 || ms >= arrivals[index - 1])) {
      delivery.fragments_ms = arrivals;
    }
    return { first_text_ms: times[0], last_text_ms: times.at(-1), fragments_ms: times };
  }
}

function deliveryWindow(state, userID, terminal) {
  const admission = state.timingAdmissions.get(userID);
  const start = admission?.arrival;
  const end = terminal.arrival;
  if (!start?.scope.valid || !monotonicTime(start.ms) || !monotonicTime(end?.ms)
      || start.scope !== end.scope || end.ms < start.ms) return;
  const anchor = admission.anchor;
  if (start.scope.relative) {
    if (!monotonicTime(anchor?.anchor_before_ms) || !monotonicTime(anchor?.anchor_after_ms)
        || anchor.anchor_before_ms < start.ms || anchor.anchor_before_ms > anchor.anchor_after_ms) return;
    // A sleep or a local clock step can break the assumption of a constant
    // offset. Wall readings can only veto evidence, never align two clocks.
    if (!start.offset || !end.offset || start.offset.low > end.offset.high || end.offset.low > start.offset.high) return;
  }
  return { scope: start.scope, start_ms: start.ms, end_ms: end.ms, ...anchor };
}

export function turnTiming(turn, timeline, state, terminal) {
  const assistantMessages = timeline.filter(({ type }) => type === 'assistant');
  const assistants = new Map(assistantMessages.map((message) => [message.id, message]));
  const start = turn.user.time?.created;
  const matched = terminal?.userID === turn.user.id && (turn.final ? terminal.outcome === 'completed' : turn.abandoned);
  const live = matched && terminal.live;
  const outcome = matched ? terminal.outcome : turn.final ? 'completed' : turn.failed ? 'error' : undefined;
  const metrics = {
    ...(live ? { live: true } : {}),
    ...(matched ? { end_ms: terminal.end_ms } : {}),
    ...(wallTime(start) ? { start_ms: start } : {}),
    ...(outcome ? { outcome } : {}),
  };
  const samples = [...state.streamTiming.values()].filter((sample) => assistants.has(sample.messageID)
    || assistants.has(sample.originalID));
  const delivery = live ? deliveryWindow(state, turn.user.id, terminal) : undefined;
  if (live && state.streamTiming.size < timingEvidenceLimit
      && assistantMessages.every(({ id, content }) => isDeepStrictEqual(assistants.get(id).content, content))) {
    Object.assign(metrics, completeTextEvents(assistants, samples, start, terminal.end_ms, delivery));
  }
  if (delivery) {
    const { scope: _scope, ...window } = delivery;
    metrics.delivery = window;
  }
  const failures = live && wallTime(start) ? samples.filter((sample) =>
    (sample.type === 'session.retry.scheduled' || sample.type === 'session.step.failed')
    && sample.time >= start && sample.time <= terminal.end_ms) : [];
  let retries = 0;
  for (const [id, message] of assistants) {
    const attempts = [
      message.retry?.attempt, ...failures.filter((sample) => sample.messageID === id && sample.type === 'session.retry.scheduled')
        .map((sample) => sample.attempt),
    ].filter((attempt) => Number.isSafeInteger(attempt) && attempt > 0);
    retries += new Set(attempts).size;
    if (message.error?.status === 429 || message.retry?.error?.status === 429) metrics.throttled = true;
  }
  if (retries && Number.isSafeInteger(retries) && !samples.some((sample) => sample.conflict)) metrics.retries = retries;
  if ((matched && terminal.throttled) || failures.some((sample) => sample.throttled)) metrics.throttled = true;
  const models = assistantMessages.map((message) => message.model);
  const model = models[0];
  const safeID = (id) => typeof id === 'string' && /^[a-z0-9][a-z0-9._:/-]{0,127}$/i.test(id);
  if (safeID(model?.providerID) && safeID(model?.id)
      && models.every((item) => item?.providerID === model.providerID && item?.id === model.id)) {
    metrics.provider = model.providerID;
    metrics.model = model.id;
  }
  if (Object.keys(metrics).length) return { clock: 'wall', ...metrics };
}

function mergeToolFields(previous = {}, current = {}) {
  if (!previous || !current || typeof previous !== 'object' || typeof current !== 'object'
      || Array.isArray(previous) || Array.isArray(current)) return null;
  const entries = Object.entries(previous).filter(([, value]) => value !== undefined);
  for (const [key, value] of Object.entries(current)) {
    if (value === undefined) continue;
    if (Object.hasOwn(previous, key) && previous[key] !== undefined) {
      if (!isDeepStrictEqual(previous[key], value)) return null;
    } else {
      entries.push([key, value]);
    }
  }
  return Object.fromEntries(entries);
}

function toolParts(segment) {
  const byID = new Map();
  let missingID = false;
  for (const message of segment) {
    if (message.type !== 'assistant' || !Array.isArray(message.content)) continue;
    for (const source of message.content) {
      if (source?.type !== 'tool') continue;
      const { id, callID, time, state } = source;
      if (typeof id !== 'string' || !id || id.length > 256) {
        missingID = true;
        continue;
      }
      const names = [source.name, source.tool].filter((name) => typeof name === 'string' && name);
      const name = names[0];
      const previous = byID.get(id);
      const status = state?.status;
      const terminal = ['completed', 'error'].includes(status);
      const priorTerminal = ['completed', 'error'].includes(previous?.state?.status);
      // Running fragments can carry input and start times. Only terminal
      // fragments supply tool output, errors, or execution metadata.
      const results = terminal ? state : {};
      const priorResults = priorTerminal ? previous.state : {};
      const resultFields = ({ output, content, error }) => ({ output, content, error });
      const mergedResult = mergeToolFields(resultFields(priorResults), resultFields(results));
      const metadata = mergeToolFields(priorResults.metadata, results.metadata);
      const input = mergeToolFields(previous?.state?.input, status === 'streaming' ? undefined : state?.input);
      const partTime = mergeToolFields(previous?.time, time);
      const stateTime = mergeToolFields(previous?.state?.time, state?.time);
      const conflict = previous?.conflict || new Set(names).size > 1
        || previous?.name && name && previous.name !== name
        || previous?.callID && callID && previous.callID !== callID
        || previous?.messageID && message.id && previous.messageID !== message.id
        || terminal && priorTerminal && status !== previous.state.status
        || !input || !partTime || !stateTime || !mergedResult || !metadata
        || status === 'completed' && Boolean(state.error);
      byID.set(id, {
        id, name: name ?? previous?.name, callID: callID ?? previous?.callID,
        messageID: message.id ?? previous?.messageID, time: partTime,
        state: { ...mergedResult, input, metadata, time: stateTime, status: priorTerminal ? previous.state.status : status },
        conflict, completed: terminal || priorTerminal || previous?.completed,
      });
    }
  }
  return { parts: [...byID.values()], missingID };
}

export function nativeCommandEvidence(segment, project) {
  return commandEvidence(toolParts(segment), project);
}

function commandEvidence({ parts, missingID }, project) {
  if (typeof project !== 'string' || !isAbsolute(project)) return [];
  if (missingID) return [];
  const commands = new Map();
  const toolNames = new Set(['bash', 'shell']);
  for (const part of parts) {
    if (part.conflict) return [];
    if (!toolNames.has(part.name)) continue;
    const id = part.id;
    const state = part.state;
    const input = state?.input;
    const metadata = state?.metadata;
    const command = input?.command;
    if (state?.status !== 'completed'
        || !(typeof command === 'string' && command.length > 0)
          && !(Array.isArray(command) && command.length > 0 && command.every((item) => typeof item === 'string'))
        || !metadata || typeof metadata !== 'object' || Array.isArray(metadata)) return [];
    const exits = [metadata.exitCode, metadata.exit].filter((value) => value !== undefined);
    if (exits.length === 0 || exits.some((value) => !Number.isSafeInteger(value))
        || exits.some((value) => value !== exits[0])) return [];
    const startValues = [part.time?.ran, part.time?.start, state.time?.start]
      .filter((value) => value !== undefined);
    const endValues = [part.time?.completed, part.time?.end, state.time?.end]
      .filter((value) => value !== undefined);
    if (!startValues.length || !endValues.length
        || startValues.some((value) => !Number.isSafeInteger(value) || value !== startValues[0])
        || endValues.some((value) => !Number.isSafeInteger(value) || value !== endValues[0])) return [];
    const start = startValues[0];
    const end = endValues[0];
    if (end <= start) return [];
    const outputParts = state.content;
    const contentOutput = Array.isArray(outputParts) && outputParts.length > 0
      && outputParts.every((item) => item?.type === 'text' && typeof item.text === 'string')
      ? outputParts.map((item) => item.text).join('') : undefined;
    const output = typeof state.output === 'string' ? state.output : contentOutput;
    if (typeof output !== 'string'
        || state.output !== undefined && contentOutput !== undefined && state.output !== contentOutput) return [];
    const workdir = input.workdir ?? input.cwd;
    if (input.workdir !== undefined && input.cwd !== undefined && input.workdir !== input.cwd) return [];
    if (workdir !== undefined && (typeof workdir !== 'string' || !workdir.trim())) return [];
    // Built-in shell defaults to the session's project directory when no workdir is saved.
    const cwd = workdir === undefined ? project : resolve(project, workdir);
    const cwd_explicit = workdir !== undefined;
    const parts = Array.isArray(command) ? command : [command];
    const inspection = exits[0] === 0 && parts.some((part) => part.includes('verify-artifact'));
    const outputLimit = inspection ? 8192 : 512; // Match learning_native_inspection.MAX_RECEIPT.
    let outputEnd = 0;
    let outputChars = 0;
    for (const character of output) {
      if (outputChars === outputLimit) break;
      outputChars += 1;
      outputEnd += character.length;
    }
    const evidence = {
      command,
      output: output.slice(0, outputEnd),
      ...(inspection ? { output_truncated: outputEnd < output.length || metadata.truncated === true } : {}),
      exit_code: exits[0],
      start,
      end,
      cwd,
      cwd_explicit,
    };
    commands.set(id, evidence);
  }
  const ordered = [...commands.entries()];
  for (let index = 1; index < ordered.length; index += 1) {
    const previous = ordered[index - 1][1];
    const current = ordered[index][1];
    if (previous.end > current.start) return [];
  }
  return ordered.map(([id, evidence]) => ({ id, evidence }));
}

export function completedToolEvents(segment, project) {
  const timeline = toolParts(segment);
  const resultByID = new Map(commandEvidence(timeline, project).map((result) => [result.id, result.evidence]));
  return timeline.parts.map((part) => {
    const id = part.id;
    if (part.conflict) {
      return { id, tool: 'tool', status: 'unknown', completed: Boolean(part.completed), countable: false, native_conflict: true };
    }
    const tool = part.name ?? 'tool';
    const state = part.state?.status;
    const completed = state === 'completed' || state === 'error';
    const status = state === 'completed' ? 'ok'
      : state === 'error' || part.state?.error ? 'error' : 'unknown';
    const event = { id, tool, status, completed };
    if (completed) {
      const input = part.state?.input;
      if (['read', 'write', 'edit', 'patch'].includes(tool)) {
        const path = input?.filePath ?? input?.path;
        if (typeof path === 'string' && path.length <= 512 && typeof project === 'string') {
          event.target = [resolve(project, path)];
        }
      }
      if (tool.startsWith('mcp') && input && typeof input === 'object') {
        const content = part.state.content;
        if (Array.isArray(content) && content.length === 1 && typeof content[0]?.text === 'string'
            && content[0].text.length <= 8192) {
          event.result_sample = content[0].text;
        }
        const field = ['page_id', 'issue_id', 'issue_key', 'presentation_id'].find((name) =>
          typeof input[name] === 'string' || Number.isSafeInteger(input[name]));
        if (field && String(input[field]).length <= 512) {
          event.target = [tool.split('__').slice(0, -1).join('__'), String(input[field])];
        }
      }
      if (['bash', 'shell'].includes(tool) && typeof input?.command === 'string' && input.command.length <= 8192) {
        const exits = [part.state?.metadata?.exitCode, part.state?.metadata?.exit]
          .filter((value) => value !== undefined);
        const output = part.state.output ?? (part.state.content?.length === 1 ? part.state.content[0]?.text : undefined);
        event.command_sample = {
          command: input.command, cwd: input.workdir ?? input.cwd ?? project,
          ...(typeof output === 'string' ? { output: output.slice(-512) } : {}),
          ...(exits.length && exits.every((value) => Number.isSafeInteger(value) && value === exits[0])
            ? { exit_code: exits[0] } : {}),
        };
      }
    }
    if (resultByID.has(id)) {
      event.native_command = resultByID.get(id);
      delete event.command_sample;
    }
    return event;
  });
}

export function pendingBeforeToolUse(turn) {
  if (!turn || turn.final) return false;
  const start = turn.segment.findIndex((message) => message.id === turn.user.id);
  return start !== -1 && !turn.segment.slice(start + 1).some((message) =>
    message.type === 'assistant' && Array.isArray(message.content)
      && message.content.some((part) => part?.type === 'tool'));
}

export function selectTurn(messages) {
  const turns = completedTurns(messages);
  const lastUserIndex = messages.findLastIndex((message) => message.type === 'user');
  if (lastUserIndex < 0) return null;
  const latestCompleted = turns.at(-1);
  if (latestCompleted && messages.findIndex((message) => message.id === latestCompleted.user.id) === lastUserIndex) return latestCompleted;
  const prior = latestCompleted;
  const previousFinalIndex = prior ? messages.findIndex((message) => message.id === prior.final.id) : -1;
  const previousUserIndex = prior ? messages.findIndex((message) => message.id === prior.user.id) : -1;
  const latestPriorUserIndex = messages.findLastIndex((message, index) => index < lastUserIndex && message.type === 'user');
  return {
    user: messages[lastUserIndex],
    final: null,
    targetTurn: previousUserIndex >= 0 && previousUserIndex === latestPriorUserIndex ? messages[previousUserIndex].id : undefined,
    segment: messages.slice(previousFinalIndex >= 0 ? previousFinalIndex + 1 : 0),
  };
}

export function completedTurns(messages) {
  const users = messages.flatMap((message, index) => message.type === 'user' ? [index] : []);
  const turns = [];
  for (let userNumber = 0; userNumber < users.length; userNumber += 1) {
    const userIndex = users[userNumber];
    const nextUserIndex = users[userNumber + 1] ?? messages.length;
    let finalIndex = nextUserIndex - 1;
    while (finalIndex > userIndex && messages[finalIndex].type !== 'assistant') finalIndex -= 1;
    if (finalIndex === userIndex || !finalAssistant(messages[finalIndex])) continue;
    const previousUserIndex = userNumber > 0 ? users[userNumber - 1] : -1;
    const previousTurnCompleted = previousUserIndex >= 0
      && turns.at(-1)?.user.id === messages[previousUserIndex].id;
    turns.push({
      user: messages[userIndex],
      final: messages[finalIndex],
      targetTurn: previousTurnCompleted ? messages[previousUserIndex].id : undefined,
      segment: messages.slice(userIndex, finalIndex),
    });
  }
  return turns;
}

export function initialCursor(messages, includePending = false, inboxID) {
  if (inboxID) {
    const index = messages.findIndex((message) => message.type === 'user' && message.id === inboxID);
    if (index >= 0) return messages.findLast((message, i) => i < index && message.type === 'user')?.id;
  }
  if (includePending) return completedTurns(messages).at(-1)?.user.id;
  return messages.findLast((message) => message.type === 'user')?.id;
}

export function projectionAnchor(messages, receipt, { includePending = false, admittedID } = {}) {
  const indexOfUser = (id) => id ? messages.findIndex((message) => message.type === 'user' && message.id === id) : -1;
  const saved = receipt?.status === 'ok' ? receipt : {};
  if (indexOfUser(saved.cursor) >= 0) return { cursor: saved.cursor, recovered: true };
  const pendingIndex = indexOfUser(saved.pending);
  const admittedIndex = indexOfUser(admittedID);
  const first = [pendingIndex, admittedIndex].filter((index) => index >= 0);
  if (first.length) {
    const index = Math.min(...first);
    return {
      cursor: messages.findLast((message, offset) => offset < index && message.type === 'user')?.id,
      recovered: pendingIndex >= 0,
    };
  }
  // An absent anchor gives no evidence that earlier projected turns are new.
  const current = includePending && !admittedID ? selectTurn(messages) : null;
  const liveUser = current && !current.final ? current.user.id : undefined;
  return { cursor: initialCursor(messages, false, liveUser), recovered: false };
}

function failedAssistant(message) {
  return Boolean(message && (['error', 'content-filter'].includes(message.finish)
    || message.error || message.metadata?.error));
}

export function turnsAfter(messages, cursor) {
  const cursorIndex = cursor === undefined ? -1 : messages.findIndex((message) => message.type === 'user' && message.id === cursor);
  if (cursor !== undefined && cursorIndex < 0) return [];
  const completedByUser = new Map(completedTurns(messages).map((turn) => [turn.user.id, turn]));
  const users = messages.flatMap((message, index) => message.type === 'user' ? [{ message, index }] : []);
  const turns = [];
  let prior;
  for (let userNumber = 0; userNumber < users.length; userNumber += 1) {
    const { message: user, index: userIndex } = users[userNumber];
    const completed = completedByUser.get(user.id);
    if (userIndex <= cursorIndex) {
      if (completed) prior = completed;
      continue;
    }
    if (completed) {
      turns.push(completed);
      prior = completed;
      continue;
    }
    const nextUserIndex = users[userNumber + 1]?.index ?? messages.length;
    const latestPriorUser = users[userNumber - 1]?.message;
    const segment = messages.slice(userIndex, nextUserIndex);
    turns.push({
      user,
      final: null,
      targetTurn: prior && prior.user === latestPriorUser ? prior.user.id : undefined,
      failed: failedAssistant(segment.findLast((message) => message.type === 'assistant')),
      followed: userNumber + 1 < users.length,
      segment,
    });
  }
  return turns;
}

export function confirmedNewUserTurn(messages, cursor, inboxID) {
  const turns = turnsAfter(messages, cursor);
  // Delivery identifies the new user message even if streaming finished
  // before the event consumer saw it. Legacy busy events lack that identity.
  const turn = inboxID ? turns.find((item) => item.user.id === inboxID)
    : turns.findLast((item) => !item.final);
  return turn?.user?.id ?? null;
}

export async function inventoryBeforeCompletion(inventory, readMessages, { userID, pendingAfter }) {
  const versions = await inventory;
  if (!versions) return null;
  const messages = await readMessages();
  if (!messages) return null;
  const current = selectTurn(messages);
  if (userID && current?.user.id === userID) return current.final ? null : versions;
  return (current?.user.id ?? null) === pendingAfter ? versions : null;
}

export async function reconcileProjection(messages, state, capture, { terminal = false } = {}) {
  const retry = state.retry ??= new Set();
  const advancing = new Set(turnsAfter(messages, state.cursor).map((turn) => turn.user.id));
  const turns = turnsAfter(messages).filter((turn) => advancing.has(turn.user.id) || retry.has(turn.user.id));
  for (const turn of turns) {
    const id = turn.user.id;
    const pendingKey = id + '/pending';
    if (state.excluded?.has(id) || state.abandoned?.get(id)) {
      if (advancing.has(id)) state.cursor = id;
      state.pendingSeen.delete(pendingKey);
      retry.delete(id);
      continue;
    }
    const abandoned = Boolean(state.abandoned?.has(id) || !turn.final && turn.failed && (turn.followed || terminal));
    const key = turn.final && !abandoned ? id + '/' + turn.final.id : pendingKey;
    if (turn.final && !abandoned && state.completed.has(key)) continue;
    if (!turn.final && !abandoned && state.pendingSeen.has(key)) continue;
    let accepted;
    try {
      accepted = await capture({ ...turn, abandoned });
    } catch {
      accepted = false;
    }
    if (!accepted) {
      if (accepted === false) retry.add(id);
      continue;
    }
    if (turn.final || abandoned || state.excluded?.has(id)) {
      state.completed.add(key);
      if (abandoned) state.abandoned?.set(id, true);
      if (advancing.has(id)) state.cursor = id;
      state.pendingSeen.delete(pendingKey);
      retry.delete(id);
    } else {
      state.pendingSeen.add(key);
      retry.add(id);
    }
  }
}

export function messageText(message) {
  if (message.type === 'user') return message.text;
  if (!finalAssistant(message) || !Array.isArray(message.content)) return '';
  return message.content.filter((part) => part.type === 'text').map((part) => part.text).join('\n').trim();
}

export function spawnBounded(command, args, options, {
  timeoutMs = 10_000, input, captureStdout = false, maxStdoutBytes = Infinity,
} = {}) {
  return new Promise((resolveResult) => {
    let settled = false;
    let stdout = '';
    let stdoutBytes = 0;
    let forceKillTimer;
    const child = spawn(command, args, options);
    let timeoutTimer;
    const finish = (result, preserveForceKill = false) => {
      if (settled) {
        clearTimeout(forceKillTimer);
        return;
      }
      settled = true;
      clearTimeout(timeoutTimer);
      if (!preserveForceKill) clearTimeout(forceKillTimer);
      resolveResult(result);
    };
    const terminate = () => {
      child.kill('SIGTERM');
      forceKillTimer = setTimeout(() => child.kill('SIGKILL'), 200);
      forceKillTimer.unref?.();
      finish(null, true);
    };
    timeoutTimer = setTimeout(terminate, timeoutMs);
    timeoutTimer.unref?.();
    if (captureStdout) {
      child.stdout.setEncoding('utf8');
      child.stdout.on('data', (chunk) => {
        if (settled) return;
        stdoutBytes += Buffer.byteLength(chunk);
        if (stdoutBytes > maxStdoutBytes) terminate();
        else stdout += chunk;
      });
    }
    child.once('error', () => finish(null));
    child.once('close', (code) => finish({ code, stdout }));
    if (input !== undefined) {
      child.stdin.on('error', () => {});
      child.stdin.end(input);
    }
  });
}

function wrappedSkillMatches(text, entry) {
  if (typeof text !== 'string' || typeof entry.content !== 'string' || !entry.path) return false;
  const name = entry.name ?? entry.id;
  if (typeof name !== 'string' || !name) return false;
  const base = dirname(entry.path);
  const prefix = `<skill_content name="${name}">\n# Skill: ${name}\n\n${entry.content.trim()}\n\nBase directory for this skill: ${base}\nRelative paths in this skill (e.g., scripts/, reference/) are relative to this base directory.\nNote: file list is sampled.\n\n<skill_files>\n`;
  if (!text.startsWith(prefix) || !text.endsWith('\n</skill_files>\n</skill_content>')) return false;
  const filesText = text.slice(prefix.length, -'\n</skill_files>\n</skill_content>'.length);
  const fileLines = filesText === '' ? [] : filesText.split('\n');
  if (fileLines.length > 10 || fileLines.some((line) => !/^<file>[^<>]+<\/file>$/.test(line))) return false;
  const seen = new Set();
  for (const line of fileLines) {
    const file = line.slice('<file>'.length, -'</file>'.length);
    if (!isAbsolute(file) || file.endsWith(`${sep}SKILL.md`) || seen.has(file)) return false;
    const pathFromBase = relative(dirname(entry.path), file);
    if (!pathFromBase || pathFromBase === '..' || pathFromBase.startsWith(`..${sep}`) || isAbsolute(pathFromBase)) return false;
    seen.add(file);
  }
  return true;
}

function nativeSkillAttachments(segment) {
  const attachments = [];
  for (const message of segment) {
    if (message.type === 'skill' && typeof message.skill === 'string') {
      attachments.push({ id: message.skill, text: message.text, raw: true });
    }
    if (message.type === 'user' && Array.isArray(message.skills)) {
      for (const skill of message.skills) {
        if (skill && typeof skill.id === 'string') attachments.push({ id: skill.id, name: skill.name, text: skill.text });
      }
    }
    if (message.type === 'assistant' && Array.isArray(message.content)) {
      for (const part of message.content) {
        if (part?.type !== 'tool' || part.name !== 'skill'
          || part.state?.status !== 'completed' || typeof part.state.input?.id !== 'string'
          || !Array.isArray(part.state.content)) continue;
        const texts = part.state.content.filter((item) => item?.type === 'text' && typeof item.text === 'string');
        if (texts.length === 1 && texts.length === part.state.content.length) {
          attachments.push({ id: part.state.input.id, text: texts[0].text, partID: part.id });
        }
      }
    }
  }
  return attachments;
}

// Exclusions still apply after a reconnect, when the read-time inventory
// is gone. Resolve possible sources without treating them as proof of use.
export async function projectionCatalog(ctx, project, segment, evidence) {
  const ids = new Set(nativeSkillAttachments(segment).map((item) => item.id));
  for (const message of segment) {
    if (message.type !== 'assistant' || !Array.isArray(message.content)) continue;
    for (const part of message.content) {
      if (part?.type !== 'tool' || part.state?.status !== 'completed') continue;
      const tool = part.name ?? part.tool;
      const input = part.state.input;
      if (!possibleSkillRead(tool, input)) continue;
      if (tool === 'skill') ids.add(input.id);
      else evidence.excludeCandidates.add(resolve(project, skillReadTarget(tool, input)));
    }
  }
  if (!ids.size) return [];
  const { data } = await ctx.skill.list({ location: { directory: project } });
  for (const entry of data) {
    if (ids.has(entry.id) && typeof entry.path === 'string' && isAbsolute(entry.path)) {
      evidence.excludeCandidates.add(entry.path);
    }
  }
  return data;
}

export async function verifiedSkills(segment, catalog, inventory, { disputed, excludeCandidates } = {}) {
  const skillsByID = new Map();
  for (const entry of catalog) {
    if (typeof entry.id !== 'string' || !entry.id) continue;
    const matches = skillsByID.get(entry.id) ?? [];
    matches.push(entry);
    skillsByID.set(entry.id, matches);
  }
  const enrolledByPath = new Map();
  for (const entry of inventory) {
    const matches = enrolledByPath.get(entry.path) ?? [];
    matches.push(entry);
    enrolledByPath.set(entry.path, matches);
  }
  const hasLinkedSkills = inventory.some((entry) => entry.linked === true);
  const loaded = [];
  const seen = new Set();
  for (const attached of nativeSkillAttachments(segment)) {
    const entries = skillsByID.get(attached.id);
    if (entries?.length !== 1) continue;
    const entry = entries[0];
    if (!entry?.path || typeof entry.content !== 'string') continue;
    try {
      let sourcePath = entry.path;
      let matches = enrolledByPath.get(sourcePath);
      if (!matches && hasLinkedSkills && isAbsolute(sourcePath)) {
        sourcePath = await realpath(sourcePath);
        matches = enrolledByPath.get(sourcePath);
        if (matches?.[0]?.linked !== true) continue;
      }
      if (matches?.length !== 1) continue;
      const enrolled = matches[0];
      const bytes = await readFile(sourcePath);
      const source = bytes.toString('utf8');
      const frontmatter = /^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/.exec(source);
      const currentBody = frontmatter ? source.slice(frontmatter[0].length) : source;
      const hash = createHash('sha256').update(bytes).digest('hex');
      if (enrolled.hash !== hash || entry.content !== currentBody) continue;
      if (attached.name !== undefined && attached.name !== (entry.name ?? entry.id)) continue;
      if (attached.raw ? attached.text !== currentBody : !wrappedSkillMatches(attached.text, entry)) continue;
      if (disputed?.has(attached.partID)) {
        excludeCandidates?.add(sourcePath);
        continue;
      }
      const key = `${sourcePath}\0${hash}\0${enrolled.snapshot_hash}`;
      if (seen.has(key)) continue;
      seen.add(key);
      loaded.push({ path: sourcePath, hash, snapshot_hash: enrolled.snapshot_hash });
    } catch {
      // An attachment without a readable source cannot certify a file binding.
    }
  }
  return loaded;
}

export function possibleSkillRead(tool, input) {
  if (tool === 'skill') return typeof input?.id === 'string' && Boolean(input.id);
  if (tool !== 'read') return false;
  const path = input?.filePath ?? input?.path;
  return typeof path === 'string' && (path === 'SKILL.md' || path.endsWith('/SKILL.md'));
}

export function skillReadTarget(tool, input) {
  return tool === 'skill' ? input?.id : input?.filePath ?? input?.path;
}

function skillReadText(content) {
  if (typeof content === 'string') return content;
  if (Array.isArray(content) && content.length === 1 && content[0]?.type === 'text'
      && typeof content[0].text === 'string') return content[0].text;
  return undefined;
}

export function skillReadFingerprint(content) {
  const text = skillReadText(content);
  return text === undefined ? undefined : createHash('sha256').update(text).digest('hex');
}

export function reconciledSkillReads(segment, calls, userID) {
  const { parts } = toolParts(segment);
  const byID = new Map(parts.map((part) => [part.id, part]));
  const byCallID = new Map();
  const disputed = new Set(parts.filter((part) => part.conflict).map((part) => part.id));
  for (const part of parts) {
    // The V2 session context exposes only AssistantTool.id. Older tool
    // projections identify the call explicitly and also carry a part ID.
    const callID = part.callID ?? part.id;
    const matches = byCallID.get(callID) ?? [];
    if (matches.length) {
      disputed.add(matches[0].id);
      disputed.add(part.id);
    }
    matches.push(part);
    byCallID.set(callID, matches);
  }
  const excludeCandidates = new Set();
  const confirmedByPart = new Map();
  for (const [id, call] of calls) {
    const matches = byCallID.get(id) ?? [];
    const [part] = matches;
    const direct = byID.get(id);
    if (!part && !direct && call.userID !== userID) continue;
    const projectedContent = part?.state.content ?? part?.state.output;
    if (call.conflict || call.userID !== userID || matches.length !== 1 || direct && direct !== part || part.conflict
        || part.state.status !== 'completed' || part.messageID !== call.messageID || part.name !== call.tool
        || skillReadTarget(part.name, part.state.input) !== call.target
        || projectedContent !== undefined && call.fingerprint !== undefined
          && skillReadFingerprint(projectedContent) !== call.fingerprint) {
      if (direct) disputed.add(direct.id);
      for (const match of matches) disputed.add(match.id);
      for (const path of call.verifiedPaths) excludeCandidates.add(path);
    } else if (call.evidence) {
      confirmedByPart.set(part.id, call.evidence.map((entry) => ({ ...entry, id: part.id })));
    }
  }
  const reads = parts.flatMap(({ id }) => disputed.has(id) ? [] : confirmedByPart.get(id) ?? []);
  for (const id of disputed) {
    for (const { path } of confirmedByPart.get(id) ?? []) excludeCandidates.add(path);
  }
  return { reads, disputed, excludeCandidates };
}

export async function confirmedSkillRead(call, project, catalog, before, after) {
  const { id, tool, input, result } = call;
  if (call.status !== 'completed' || !possibleSkillRead(tool, input)
      || typeof id !== 'string' || !id || id.length > 256 || !before || !after) return [];
  const stable = after.filter((entry) => typeof entry.hash === 'string' && entry.hash
    && typeof entry.snapshot_hash === 'string' && entry.snapshot_hash
    && before.some((previous) => previous.path === entry.path && previous.hash === entry.hash
      && previous.snapshot_hash === entry.snapshot_hash));
  const text = skillReadText(result?.content);
  if (text === undefined) return [];
  if (tool === 'skill') {
    const evidence = await verifiedSkills([{
      type: 'assistant', content: [{
        type: 'tool', id, name: tool, state: { status: 'completed', input, content: [{ type: 'text', text }] },
      }],
    }], catalog, stable);
    return evidence.map((entry) => ({ ...entry, id }));
  }
  const requested = resolve(project, input.filePath ?? input.path);
  try {
    const matches = stable.filter((entry) => entry.path === requested);
    const projectPath = relative(project, requested);
    if (!matches.length && projectPath && projectPath !== '..'
        && !projectPath.startsWith('..' + sep) && !isAbsolute(projectPath)) {
      // The session root can be an OS alias, such as /var on macOS.
      // Resolve only that root. Nested symlinks still need linked enrollment.
      const rooted = resolve(await realpath(project), projectPath);
      matches.push(...stable.filter((entry) => entry.path === rooted));
    }
    if (!matches.length && stable.some((entry) => entry.linked === true)) {
      const canonical = await realpath(requested);
      matches.push(...stable.filter((entry) => entry.linked === true && entry.path === canonical));
    }
    if (matches.length !== 1) return [];
    const { path, hash, snapshot_hash } = matches[0];
    const bytes = await readFile(path);
    if (hash !== createHash('sha256').update(bytes).digest('hex')
        || !Buffer.from(text, 'utf8').equals(bytes)) return [];
    return [{ path, hash, snapshot_hash, id }];
  } catch {
    return [];
  }
}

export async function consumeWithReconnect(subscribe, consume, signal, {
  baseDelayMs = 100,
  maxDelayMs = 5000,
  onConnected,
  clock,
} = {}) {
  let delayMs = baseDelayMs;
  while (!signal.aborted) {
    const connectionAbort = new AbortController();
    const abortConnection = () => connectionAbort.abort();
    signal.addEventListener('abort', abortConnection, { once: true });
    let iterator;
    let streamEnded = false;
    let pending = Promise.resolve();
    let queued = 0;
    const subscribedAt = Date.now();
    let liveAfter;
    let scope = { valid: true, relative: clock?.relative };
    try {
      const events = subscribe(connectionAbort.signal);
      iterator = events[Symbol.asyncIterator]();
      // Attach next() before reconciliation: SDK streams are lazy iterables.
      // Convert rejection to data immediately so it cannot become unhandled
      // while onConnected is still reading the durable projection.
      const read = () => iterator.next().then(
        (result) => {
          const before = clock?.relative ? clock.wall?.() : undefined;
          const ms = clock?.now();
          const after = clock?.relative ? clock.wall?.() : undefined;
          // Recovery and events created before this live interval are not
          // delivery evidence. Native time is used only as a freshness check.
          const created = result.value?.created;
          const arrival = monotonicTime(ms) && wallTime(created) && created > liveAfter
            ? { ms, scope } : undefined;
          if (arrival && wallTime(before) && wallTime(after) && after >= before) {
            arrival.offset = { low: before - ms - 1, high: after - ms + 1 };
          }
          return { result, arrival, current: wallTime(created) && created > subscribedAt };
        },
        (error) => ({ error }),
      );
      let nextResult = read();
      if (onConnected) await onConnected();
      liveAfter = Date.now();
      while (!signal.aborted) {
        const outcome = await nextResult;
        if (outcome.error) throw outcome.error;
        const { value: event, done } = outcome.result;
        if (done) {
          streamEnded = true;
          break;
        }
        if (signal.aborted) return;
        queued++;
        pending = pending.then(async () => {
          try {
            if (!signal.aborted) await consume(event, outcome.arrival, outcome.current);
          } catch {
            // A single event must not take down the subscription.
          } finally {
            queued--;
          }
        });
        // Keep processing ordered while observing arrival independently of
        // projection and journal I/O. Backpressure invalidates active windows.
        if (!clock) {
          await pending;
        } else if (queued >= 128) {
          scope.valid = false;
          await pending;
          scope = { valid: true, relative: clock?.relative };
          liveAfter = Date.now();
        }
        if (!signal.aborted) nextResult = read();
      }
    } catch {
      // Reconnect after a dropped or failed event stream.
    } finally {
      await pending;
      signal.removeEventListener('abort', abortConnection);
      if (iterator && !streamEnded) {
        connectionAbort.abort();
        try {
          await iterator.return?.();
        } catch {
          // Closing a failed stream is best-effort.
        }
      }
    }
    if (signal.aborted) return;
    await new Promise((resolveDelay) => {
      if (signal.aborted) return resolveDelay();
      const timer = setTimeout(done, delayMs);
      function done() {
        signal.removeEventListener('abort', onAbort);
        resolveDelay();
      }
      function onAbort() {
        clearTimeout(timer);
        done();
      }
      signal.addEventListener('abort', onAbort, { once: true });
    });
    delayMs = Math.min(maxDelayMs, Math.max(baseDelayMs, delayMs * 2));
  }
}
