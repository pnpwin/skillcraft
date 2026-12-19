import { createHash } from 'node:crypto';
import { spawn } from 'node:child_process';
import { accessSync, constants, statSync } from 'node:fs';
import { open, readFile, realpath } from 'node:fs/promises';
import { userInfo } from 'node:os';
import { dirname, isAbsolute, relative, resolve, sep } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';

const SKILLCRAFT_GIT_SOURCE = /^github:pnpwin\/skillcraft#(?:main|[0-9a-f]{40})::path:plugins\/skillcraft$/;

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
  'session.execution.succeeded', 'session.execution.failed', 'session.execution.interrupted',
  'session.status', 'session.idle',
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

export function nativeCommandEvidence(segment, project) {
  if (typeof project !== 'string' || !isAbsolute(project)) return [];
  const commands = new Map();
  const toolNames = new Set(['bash', 'shell']);
  for (const message of segment) {
    if (message.type !== 'assistant' || !Array.isArray(message.content)) continue;
    for (const part of message.content) {
      if (part?.type !== 'tool') continue;
      // Without a stable ID the native call cannot be tied to the matching
      // terminal tool event, and the complete tool set is ambiguous.
      if (typeof part.id !== 'string' || !part.id || part.id.length > 256) return [];
      const names = [part.name, part.tool].filter((name) => typeof name === 'string');
      if (!names.some((name) => toolNames.has(name))) continue;
      if (names.some((name) => !toolNames.has(name)) || new Set(names).size !== 1) return [];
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
      const prior = commands.get(id);
      const signature = createHash('sha256')
        .update(JSON.stringify({ command, exit_code: exits[0], start, end, cwd, cwd_explicit, callID: part.callID }))
        .update('\0')
        .update(output)
        .digest('hex');
      if (prior !== undefined && prior.signature !== signature) return [];
      commands.set(id, { signature, evidence });
    }
  }
  const ordered = [...commands.entries()];
  for (let index = 1; index < ordered.length; index += 1) {
    const previous = ordered[index - 1][1].evidence;
    const current = ordered[index][1].evidence;
    if (previous.end > current.start) return [];
  }
  return ordered.map(([id, result]) => ({ id, evidence: result.evidence }));
}

export function completedToolEvents(segment, project) {
  const events = new Map();
  for (const message of segment) {
    if (message.type !== 'assistant' || !Array.isArray(message.content)) continue;
    for (const part of message.content) {
      if (part?.type !== 'tool') continue;
      const id = part.id;
      if (typeof id !== 'string' || !id || id.length > 256) continue;
      const tool = typeof part.name === 'string' && part.name ? part.name
        : typeof part.tool === 'string' && part.tool ? part.tool : 'tool';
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
      const previous = events.get(id);
      if (!previous || (completed && !previous.completed)) {
        events.set(id, event);
      } else if (previous.completed === completed && JSON.stringify(previous) !== JSON.stringify(event)) {
        events.set(id, { id, tool: 'tool', status: 'unknown', completed, countable: false });
      }
    }
  }
  const resultByID = new Map(nativeCommandEvidence(segment, project).map((result) => [result.id, result.evidence]));
  for (const event of events.values()) {
    if (['bash', 'shell'].includes(event.tool) && event.completed && resultByID.has(event.id)) {
      event.native_command = resultByID.get(event.id);
      delete event.command_sample;
    }
  }
  return [...events.values()];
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

export function turnsAfter(messages, cursor) {
  const cursorIndex = cursor === undefined ? -1 : messages.findIndex((message) => message.type === 'user' && message.id === cursor);
  if (cursor !== undefined && cursorIndex < 0) return [];
  const completedByUser = new Map(completedTurns(messages).map((turn) => [turn.user.id, turn]));
  const indexes = new Map(messages.map((message, index) => [message, index]));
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
    const previousFinal = prior ? indexes.get(prior.final) : -1;
    const latestPriorUser = users[userNumber - 1]?.message;
    turns.push({
      user,
      final: null,
      targetTurn: prior && prior.user === latestPriorUser ? prior.user.id : undefined,
      segment: messages.slice(previousFinal >= 0 ? previousFinal + 1 : 0, nextUserIndex),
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

export async function reconcileProjection(messages, state, capture) {
  for (const turn of turnsAfter(messages, state.cursor)) {
    if (state.abandoned?.get(turn.user.id)) {
      state.cursor = turn.user.id;
      state.pendingSeen.delete(`${turn.user.id}/pending`);
      continue;
    }
    const key = `${turn.user.id}/${turn.final?.id ?? 'pending'}`;
    if (turn.final && state.completed.has(key)) continue;
    if (!turn.final && state.pendingSeen.has(key)) continue;
    const accepted = await capture(turn);
    if (!accepted) break;
    if (turn.final) {
      state.completed.add(key);
      state.cursor = turn.user.id;
      state.pendingSeen.delete(`${turn.user.id}/pending`);
    } else state.pendingSeen.add(key);
  }
}

export function messageText(message) {
  if (message.type === 'user') return message.text;
  if (!finalAssistant(message)) return '';
  return message.content.filter((part) => part.type === 'text').map((part) => part.text).join('\n').trim();
}

export function spawnBounded(command, args, options, { timeoutMs = 10_000, input, captureStdout = false } = {}) {
  return new Promise((resolveResult) => {
    let settled = false;
    let stdout = '';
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
    timeoutTimer = setTimeout(() => {
      child.kill('SIGTERM');
      forceKillTimer = setTimeout(() => child.kill('SIGKILL'), 200);
      forceKillTimer.unref?.();
      finish(null, true);
    }, timeoutMs);
    timeoutTimer.unref?.();
    if (captureStdout) {
      child.stdout.setEncoding('utf8');
      child.stdout.on('data', (chunk) => { stdout += chunk; });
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
          attachments.push({ id: part.state.input.id, text: texts[0].text });
        }
      }
    }
  }
  return attachments;
}

export async function verifiedSkills(segment, catalog, inventory) {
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

export async function consumeWithReconnect(subscribe, consume, signal, {
  baseDelayMs = 100,
  maxDelayMs = 5000,
  onConnected,
} = {}) {
  let delayMs = baseDelayMs;
  while (!signal.aborted) {
    const connectionAbort = new AbortController();
    const abortConnection = () => connectionAbort.abort();
    signal.addEventListener('abort', abortConnection, { once: true });
    let iterator;
    let streamEnded = false;
    try {
      const events = subscribe(connectionAbort.signal);
      iterator = events[Symbol.asyncIterator]();
      // Attach next() before reconciliation: SDK streams are lazy iterables.
      // Convert rejection to data immediately so it cannot become unhandled
      // while onConnected is still reading the durable projection.
      let nextResult = iterator.next().then(
        (result) => ({ result }),
        (error) => ({ error }),
      );
      if (onConnected) await onConnected();
      while (!signal.aborted) {
        const outcome = await nextResult;
        if (outcome.error) throw outcome.error;
        const { value: event, done } = outcome.result;
        if (done) {
          streamEnded = true;
          break;
        }
        if (signal.aborted) return;
        try {
          await consume(event);
        } catch {
          // A single event must not take down the subscription.
        }
        if (!signal.aborted) {
          nextResult = iterator.next().then(
            (result) => ({ result }),
            (error) => ({ error }),
          );
        }
      }
    } catch {
      // Reconnect after a dropped or failed event stream.
    } finally {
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
