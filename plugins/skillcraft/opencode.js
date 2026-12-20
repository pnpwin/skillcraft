import { readFile, realpath } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { basename, dirname, isAbsolute, resolve } from 'node:path';
import { existsSync } from 'node:fs';
import { homedir } from 'node:os';
import { setTimeout as delay } from 'node:timers/promises';
import { OpenCode } from '@opencode/client';
import { fallback as serviceRegistration, Service } from '@opencode/client/service';
import { Plugin, Skill } from '@opencode/plugin';
import { parse } from 'yaml';
import {
  admitTurnTiming, collectStreamTiming, completedModelSteps, completedToolEvents, confirmedNewUserTurn,
  confirmedSkillRead, consumeWithReconnect, deliveryClock, homeLearningModel, homeSkillcraftPackage, initialCursor, learningEventPhase, nativeTerminalTiming,
  inventoryBeforeCompletion, learningEventTypes, localServiceEndpoint, messageText,
  pendingBeforeToolUse, possibleSkillRead, projectionAnchor, projectionCatalog, reconciledSkillReads, reconcileProjection, selectTurn,
  skillReadFingerprint, skillReadTarget, spawnBounded, startSchedulerLifecycle, turnsAfter, turnTiming, turnUsage, verifiedSkills,
} from './src/opencode/learning.js';

const skillID = Skill.ID.make('skillcraft');
const skillPath = fileURLToPath(new URL('./skills/skillcraft/SKILL.md', import.meta.url));
const learningPath = fileURLToPath(new URL('./skills/skillcraft/scripts/learning.py', import.meta.url));
const lifecyclePath = fileURLToPath(new URL('./skills/skillcraft/scripts/learning_agent_lifecycle.py', import.meta.url));
let lifecycleStarted = false;

function localClient(endpoint) {
  return OpenCode.make({
    baseUrl: endpoint.url,
    headers: Service.headers(endpoint),
    fetch: (input, init) => fetch(input, { ...init, redirect: 'error' }),
  });
}

async function checkSchedulerOnStartup() {
  // OpenCode can set up one module for several Locations in the same service.
  if (lifecycleStarted || process.platform !== 'darwin' || process.env.SKILLCRAFT_LEARNING_INTERNAL === '1'
      || !existsSync(lifecyclePath)) return;
  lifecycleStarted = true;
  const home = await realpath(homedir());
  const signal = AbortSignal.timeout(5000);
  while (!signal.aborted) {
    const endpoint = await localServiceEndpoint(serviceRegistration(), process.pid).catch((error) => {
      if (error.code === 'ENOENT') return null;
      throw error;
    });
    if (endpoint) {
      const packageSpec = await homeSkillcraftPackage(localClient(endpoint), home, process.pid, skillPath, signal);
      if (packageSpec) {
        startSchedulerLifecycle(lifecyclePath, packageSpec);
        return;
      }
    }
    await delay(500, undefined, { signal, ref: false });
  }
}

function pythonExecutable() {
  const configured = process.env.SKILLCRAFT_VENV;
  const dataDirectory = process.env.XDG_DATA_HOME || resolve(homedir(), '.local/share');
  const candidate = configured
    ? resolve(configured, 'bin/python')
    : resolve(dataDirectory, 'skillcraft/venv/bin/python');
  return existsSync(candidate) ? candidate : (process.env.PYTHON || 'python3');
}

async function observeReceipt(input) {
  const result = await spawnBounded(pythonExecutable(), ['-B', learningPath, 'observe'], {
    cwd: input.project,
    stdio: ['pipe', 'pipe', 'ignore'],
    env: { ...process.env, SKILLCRAFT_CAPTURE_RECEIPT: '2' },
  }, { input: JSON.stringify(input), captureStdout: true });
  if (result?.code !== 0) return null;
  try {
    return JSON.parse(result.stdout);
  } catch {
    return null;
  }
}

function acceptedReceipt(receipt, role) {
  return receipt?.status === 'inserted' || receipt?.status === 'duplicate'
    || role === 'abandoned' && receipt?.status === 'abandoned';
}

function excludedReceipt(receipt) {
  return receipt?.status === 'rejected' && receipt.reason === 'excluded';
}

export async function observe(input) {
  return acceptedReceipt(await observeReceipt(input), input.role);
}

function projectInventoryArgs(project) {
  return ['-B', learningPath, 'inventory', project];
}

export async function inventory(project) {
  const result = await spawnBounded(pythonExecutable(), projectInventoryArgs(project), {
    cwd: project,
    stdio: ['ignore', 'pipe', 'ignore'],
    env: process.env,
  }, { captureStdout: true });
  if (result?.code !== 0) return null;
  try {
    const data = JSON.parse(result.stdout);
    return Array.isArray(data) ? data : null;
  } catch {
    return null;
  }
}

function pendingTurns(receipt) {
  if (receipt?.status !== 'ok') return [];
  return receipt.pending_turns ?? (receipt.pending ? [receipt.pending] : []);
}

function sessionState(messages, receipt, options) {
  const { cursor, recovered } = projectionAnchor(messages, receipt, options);
  return {
    cursor,
    historyTail: recovered ? undefined : cursor,
    retry: new Set(pendingTurns(receipt)),
    accepted: new Set(receipt?.status === 'ok' && receipt.cursor && receipt.cursor_abandoned !== true ? [receipt.cursor] : []),
    completed: new Set(),
    pendingSeen: new Set(),
    excluded: new Set(),
    abandoned: new Map(receipt?.status === 'ok' && receipt.cursor && receipt.cursor_abandoned === true
      ? [[receipt.cursor, true]] : []),
    abandonReasons: new Map(),
    userWrites: new Map(),
    baselines: new Map(),
    readCalls: new Map(),
    timingAdmissions: new Map(),
    timingUsers: new Set(),
    timingTerminals: new Set(),
    streamTiming: new Map(),
    pendingBaseline: null,
  };
}

function resolvedModelArgument(model) {
  if (typeof model?.providerID !== 'string' || !model.providerID.trim()
      || typeof model?.id !== 'string' || !model.id.trim()) return null;
  return `${model.providerID}/${model.id}`;
}

function nativeInventoryArgs(project, model) {
  const resolvedModel = resolvedModelArgument(model);
  const args = ['-B', learningPath, 'native-inventory', project, 'opencode'];
  if (resolvedModel) args.push('--model', resolvedModel);
  return args;
}

function withScopeRoot(input, scopeRoot) {
  return typeof scopeRoot === 'string' && scopeRoot ? { ...input, scope_root: scopeRoot } : input;
}

async function bootstrap(project, model) {
  const args = nativeInventoryArgs(project, model);
  const result = await spawnBounded(pythonExecutable(), args, {
    cwd: project,
    stdio: ['ignore', 'pipe', 'ignore'],
    env: process.env,
  }, { captureStdout: true });
  if (result?.code !== 0) return null;
  try {
    const inventory = JSON.parse(result.stdout);
    return typeof inventory?.root === 'string' && isAbsolute(inventory.root)
      && Array.isArray(inventory.versions) ? inventory : null;
  } catch {
    return null;
  }
}

function baselineForTurn(state, userID, messages) {
  if (state.baselines.has(userID)) return state.baselines.get(userID);
  const pending = state.pendingBaseline;
  if (!pending) return null;
  const index = pending.afterUserID === undefined ? -1
    : messages.findIndex((message) => message.type === 'user' && message.id === pending.afterUserID);
  if (pending.afterUserID !== undefined && index < 0) return null;
  const nextUser = messages.slice(index + 1).find((message) => message.type === 'user');
  if (nextUser?.id !== userID) return null;
  state.pendingBaseline = null;
  state.baselines.set(userID, pending.inventory);
  return pending.inventory;
}

async function rememberStart({ session, messages }, state, event, readMessages) {
  const project = session.location.directory;
  const current = selectTurn(messages);
  if (event.type !== 'session.status') {
    // OpenCode promotes an inbox item to a message with the same ID.
    const { inboxID } = event.data;
    if (!inboxID || state.baselines.get(inboxID)) return;
    const turn = turnsAfter(messages, state.cursor).find(({ user }) => user.id === inboxID);
    if (turn?.final || (!turn && event.type === 'session.inbox.delivered')) return;
    if (!turn && messages.some((message) => message.id === inboxID)) return;
    const anchor = { userID: inboxID, ...(turn ? {} : { pendingAfter: current?.user.id ?? null }) };
    const versions = await inventoryBeforeCompletion(inventory(project), readMessages, anchor);
    if (versions && !state.baselines.get(inboxID)) state.baselines.set(inboxID, versions);
    return;
  }
  if (current && !current.final) {
    baselineForTurn(state, current.user.id, messages);
    if (!state.baselines.get(current.user.id)) {
      const versions = await inventoryBeforeCompletion(inventory(project), readMessages, {
        userID: current.user.id,
      });
      if (versions && !state.baselines.get(current.user.id)) state.baselines.set(current.user.id, versions);
    }
  } else if (!state.pendingBaseline) {
    const afterUserID = current?.user.id;
    const versions = await inventoryBeforeCompletion(inventory(project), readMessages, { pendingAfter: afterUserID ?? null });
    if (versions) state.pendingBaseline = { afterUserID, inventory: versions };
  }
}

function recordUser(project, sessionID, turn, scopeRoot, state, model = turn.user.model) {
  const userID = turn.user.id;
  if (state.userWrites.has(userID)) return state.userWrites.get(userID);
  const targetTurn = state.accepted.has(turn.targetTurn) ? turn.targetTurn : undefined;
  const admission = state.timingAdmissions.get(userID);
  const live = admission && !state.timingUsers.has(userID);
  const provider = live && resolvedModelArgument(model) ? model.providerID : undefined;
  const before = live && admission.arrival?.scope.relative ? deliveryClock?.now() : undefined;
  const write = observeReceipt(withScopeRoot({
    project, harness: 'opencode', session: sessionID, turn: turn.user.id, role: 'user',
    text: messageText(turn.user), loaded: [], target_turn: targetTurn, defer_feedback: true,
    artifact_snapshot: pendingBeforeToolUse(turn),
    ...(live ? { capture_facts: { journal: { timing: { live: true, provider } } } } : {}),
    diagnostic: targetTurn ? undefined : 'No immediately preceding captured assistant turn is available for feedback association.',
  }, scopeRoot)).then((receipt) => {
    if (before !== undefined && receipt?.status === 'inserted' && state.timingAdmissions.get(userID) === admission) {
      const after = deliveryClock?.now();
      if (after !== undefined) admission.anchor = { anchor_before_ms: before, anchor_after_ms: after };
    }
    if (excludedReceipt(receipt)) excludeTurn(state, userID);
    if (acceptedReceipt(receipt, 'user') && state.timingAdmissions.has(userID)) state.timingUsers.add(userID);
    return receipt;
  }).finally(() => state.userWrites.delete(userID));
  state.userWrites.set(userID, write);
  return write;
}

function journalFacts(turn, { reads, excludeCandidates }, timeline, state, terminalTiming) {
  const usage = turnUsage(timeline);
  const timing = turnTiming(turn, timeline, state, terminalTiming);
  const started = turn.user.time?.created;
  const finished = turn.final?.time?.completed;
  return {
    client: 'opencode',
    ...(Number.isSafeInteger(started) && started > 0 ? { started_at_ms: started } : {}),
    ...(Number.isSafeInteger(finished) && finished > 0 ? { finished_at_ms: finished } : {}),
    ...(reads.length ? { reads } : {}),
    ...(usage ? { usage } : {}),
    ...(timing ? { timing } : {}),
    ...(excludeCandidates.size ? { exclude_candidates: [...excludeCandidates].map((path) => ({ path })) } : {}),
  };
}

function forgetTurn(state, userID, timeline = []) {
  state.baselines.delete(userID);
  state.abandonReasons.delete(userID);
  state.timingAdmissions.delete(userID);
  state.timingUsers.delete(userID);
  const messageIDs = new Set(timeline.map(({ id }) => id));
  for (const [id, sample] of state.streamTiming) {
    if (!state.timingAdmissions.size || messageIDs.has(sample.messageID) || messageIDs.has(sample.originalID)) {
      state.streamTiming.delete(id);
    }
  }
  for (const [id, pending] of state.readCalls) {
    if (pending.userID === userID) state.readCalls.delete(id);
  }
}

function excludeTurn(state, userID) {
  forgetTurn(state, userID);
  state.accepted.delete(userID);
  state.excluded.add(userID);
  state.historyTail = undefined;
}

function captureProjection(ctx, projection, state, options) {
  const prior = state.captureInFlight ?? Promise.resolve();
  const capture = prior.catch(() => {}).then(() => captureTurns(ctx, projection, state, options));
  state.captureInFlight = capture;
  return capture.finally(() => {
    if (state.captureInFlight === capture) delete state.captureInFlight;
  });
}

async function captureTurns(ctx, { session, messages }, state,
                                 { terminal = false, terminalTiming, scopeRoot } = {}) {
  const sessionID = session.id;
  const project = session.location.directory;
  await reconcileProjection(messages, state, async (turn) => {
    const userID = turn.user.id;
    const bound = turn.abandoned ? null : baselineForTurn(state, userID, messages);
    const userReceipt = await recordUser(project, sessionID, turn, scopeRoot, state);
    if (excludedReceipt(userReceipt)) return true;
    if (!acceptedReceipt(userReceipt, 'user')) return false;
    if (!turn.final && !turn.abandoned) return true;
    // OpenCode can persist tool parts on the final assistant message as well.
    const nativeTimeline = turn.final && !turn.abandoned ? [...turn.segment, turn.final] : turn.segment;
    const evidence = reconciledSkillReads(nativeTimeline, state.readCalls, userID);
    let catalog;
    try {
      catalog = await projectionCatalog(ctx, project, [turn.user, ...nativeTimeline], evidence);
    } catch {
      // Preserve the pending turn until its exclusions can be checked.
      return false;
    }
    for (const read of evidence.reads) evidence.excludeCandidates.delete(read.path);
    if (turn.abandoned) {
      const receipt = await observeReceipt(withScopeRoot({
        project, harness: 'opencode', session: sessionID, turn: userID, role: 'abandoned',
        text: '', loaded: [], diagnostic: state.abandonReasons.get(userID) ?? 'OpenCode execution failed.',
        tool_events: completedToolEvents(turn.segment, project),
        capture_facts: { journal: journalFacts({ ...turn, final: null }, evidence, nativeTimeline, state, terminalTiming) },
      }, scopeRoot));
      if (excludedReceipt(receipt)) {
        excludeTurn(state, userID);
        return true;
      }
      const closed = acceptedReceipt(receipt, 'abandoned');
      if (closed) forgetTurn(state, userID, nativeTimeline);
      return closed;
    }
    const now = await inventory(project);
    const baselineByPath = new Map((bound || []).map((entry) => [entry.path, entry.snapshot_hash]));
    const stable = now ? now.filter((entry) => baselineByPath.get(entry.path) === entry.snapshot_hash) : [];
    let loaded = [];
    let diagnostic;
    if (!bound || !now) {
      diagnostic = 'No live skill inventory baseline was available for this OpenCode turn; captured without skill attribution.';
    } else {
      try {
        loaded = await verifiedSkills(nativeTimeline, catalog, stable, evidence);
        for (const read of loaded) evidence.excludeCandidates.delete(read.path);
        diagnostic = loaded.length ? undefined : stable.length < now.length
          ? 'The enrolled skill package changed during the turn; message captured without skill attribution.'
          : 'No readable native skill attachment matching the current installed skill body was confirmed in the persisted OpenCode session projection.';
      } catch {
        // Keep the turn pending until its skill exclusions can be checked.
        return false;
      }
    }
    const toolEvents = completedToolEvents(nativeTimeline, project);
    const receipt = await observeReceipt(withScopeRoot({
      project, harness: 'opencode', session: sessionID, turn: turn.user.id, role: 'assistant',
      text: messageText(turn.final), loaded, diagnostic,
      tool_events: toolEvents,
      capture_facts: {
        available: (bound ?? []).slice(0, 128).map((entry) => basename(dirname(entry.path))),
        journal: journalFacts(turn, evidence, nativeTimeline, state, terminalTiming),
      },
      model_steps: completedModelSteps(nativeTimeline),
    }, scopeRoot));
    if (excludedReceipt(receipt)) {
      excludeTurn(state, userID);
      return true;
    }
    const assistantRecorded = acceptedReceipt(receipt, 'assistant');
    if (assistantRecorded) {
      forgetTurn(state, turn.user.id, nativeTimeline);
      state.accepted.add(turn.user.id);
      state.historyTail = undefined;
    }
    return assistantRecorded;
  }, { terminal });
}

async function listSessions(ctx) {
  const sessions = [];
  let cursor;
  do {
    const page = await ctx.session.list({ directory: ctx.location.directory, limit: 100, ...(cursor ? { cursor } : {}) });
    sessions.push(...(page.data || []));
    cursor = page.cursor?.next;
  } while (cursor);
  return sessions;
}

export default Plugin.define({
  id: 'skillcraft',
  async setup(ctx) {
    const source = await readFile(skillPath, 'utf8');
    const frontmatter = /^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/.exec(source);
    if (!frontmatter) throw Error('SkillCraft is missing YAML frontmatter');
    const metadata = parse(frontmatter[1]);
    if (metadata?.name !== 'skillcraft' || typeof metadata.description !== 'string' || !metadata.description.trim()) {
      throw Error('SkillCraft frontmatter must have its package name and a description');
    }
    await ctx.skill.transform((editor) => {
      // Preserve a standalone skill already discovered in this location.
      if (editor.get(skillID)) return;
      editor.add({
        id: skillID,
        name: Skill.Name.make(metadata.name),
        description: metadata.description,
        path: Skill.Info.fields.path.make(skillPath),
        content: source.slice(frontmatter[0].length),
      });
    });
    const abort = new AbortController();
    const sessions = new Map();
    const initializing = new Map();
    const confirmedTurns = new Map();
    const modelsByTurn = new Map();
    const bootstrapInFlight = new Set();
    const bootstrapAttempted = new Map();
    const bootstrappedProjects = new Set();
    let homeBootstrap = null;
    const scopeRoots = new Map();
    const inspectSession = async (sessionID) => {
      const session = await ctx.session.get({ sessionID });
      if (!session?.id || session.parentID || session.metadata?.skillcraft === true) return null;
      // The event stream can include other locations, whose skill catalogs differ.
      if (resolve(session.location.directory) !== resolve(ctx.location.directory)) return null;
      return { session, messages: await ctx.session.context({ sessionID }) };
    };
    const readMessages = async (sessionID) => (await inspectSession(sessionID))?.messages;
    const ensureSession = async ({ session, messages }, options = {}) => {
      const sessionID = session.id;
      const project = session.location.directory;
      let state = sessions.get(sessionID);
      if (!state) {
        if (!initializing.has(sessionID)) {
          const pending = observeReceipt({ project, opencode_cursor: sessionID }).then((receipt) => {
            const created = sessionState(messages, receipt, options);
            sessions.set(sessionID, created);
            return created;
          }).finally(() => initializing.delete(sessionID));
          initializing.set(sessionID, pending);
        }
        state = await initializing.get(sessionID);
      }
      const hasUser = (id) => messages.some((message) => message.type === 'user' && message.id === id);
      const cursor = state.cursor;
      if (cursor && !hasUser(cursor)) {
        const receipt = await observeReceipt({ project, opencode_cursor: sessionID });
        if (state.cursor === cursor) {
          const { cursor: anchor, recovered } = projectionAnchor(messages, receipt, options);
          state.cursor = anchor;
          state.historyTail = recovered ? undefined : anchor;
          if (receipt?.status === 'ok') {
            for (const id of pendingTurns(receipt)) state.retry.add(id);
            if (receipt.cursor && receipt.cursor_abandoned === true) {
              state.abandoned.set(receipt.cursor, true);
              state.accepted.delete(receipt.cursor);
            } else if (receipt.cursor) {
              state.accepted.add(receipt.cursor);
            }
          }
        }
      } else if (options.admittedID && options.admittedID === state.historyTail && hasUser(options.admittedID)) {
        // Startup can see an admitted live prompt before its inbox event.
        state.cursor = initialCursor(messages, false, options.admittedID);
        state.historyTail = undefined;
      }
      return state;
    };
    const maybeBootstrapHome = (project) => {
      if (homeBootstrap || abort.signal.aborted) return;
      homeBootstrap = (async () => {
        const home = await realpath(homedir());
        if (home === project) return true;
        const endpoint = await localServiceEndpoint(serviceRegistration(), process.pid);
        if (!endpoint) return false;
        const client = localClient(endpoint);
        const signal = AbortSignal.any([abort.signal, AbortSignal.timeout(5000)]);
        const model = await homeLearningModel(client, home, process.pid, skillPath, signal);
        if (signal.aborted || !resolvedModelArgument(model)) return false;
        return (await bootstrap(home, model))?.root === home;
      })().catch(() => false).then((enrolled) => {
        if (!enrolled) homeBootstrap = null;
      });
    };
    const maybeBootstrap = async (sessionID, userID, model) => {
      if (confirmedTurns.get(sessionID) !== userID) return;
      const projection = await inspectSession(sessionID);
      const current = projection && selectTurn(projection.messages);
      if (current?.user.id !== userID) return;
      const project = resolve(projection.session.location.directory);
      const hasModel = Boolean(resolvedModelArgument(model));
      if (bootstrappedProjects.has(project)) {
        if (hasModel) maybeBootstrapHome(project);
        return;
      }
      if (!hasModel && scopeRoots.has(project)) return;
      const key = `${project}\0${userID}`;
      const turnKey = `${sessionID}\0${userID}`;
      if (bootstrapInFlight.has(key) || bootstrapAttempted.get(turnKey) === hasModel) return;
      bootstrapAttempted.set(turnKey, hasModel);
      bootstrapInFlight.add(key);
      try {
        const inventory = await bootstrap(project, model);
        if (inventory) {
          if (hasModel) {
            bootstrappedProjects.add(project);
            maybeBootstrapHome(project);
          }
          scopeRoots.set(project, inventory.root);
          const state = sessions.get(sessionID);
          if (!current.final && state && !state.baselines.get(userID)) {
            const versions = await inventoryBeforeCompletion(inventory.versions, () => readMessages(sessionID), { userID });
            if (versions && !state.baselines.get(userID)) state.baselines.set(userID, versions);
          }
        }
      } catch {
        // A missing model, disabled scope, or unavailable Python runtime never prompts the user.
      } finally {
        bootstrapInFlight.delete(key);
        if (hasModel) modelsByTurn.delete(turnKey);
      }
      const lateModel = modelsByTurn.get(turnKey);
      if (!hasModel && lateModel) await maybeBootstrap(sessionID, userID, lateModel);
    };
    const promptRegistration = await ctx.session.hook('prompt', async (input) => {
      try {
        const projection = await inspectSession(input.sessionID);
        if (projection) await ensureSession(projection, { admittedID: input.messageID });
      } catch {
        // The event subscriber still handles prompts that the hook cannot inspect.
      }
    });
    const modelRegistration = await ctx.session.hook('experimental.model.resolve', async (input) => {
      if (input.kind !== 'primary' || !resolvedModelArgument(input.model)) return;
      const projection = await inspectSession(input.sessionID);
      if (!projection) return;
      const turn = selectTurn(projection.messages);
      if (!turn || turn.final) return;
      const key = `${input.sessionID}\0${turn.user.id}`;
      modelsByTurn.set(key, input.model);
      await maybeBootstrap(input.sessionID, turn.user.id, input.model);
      const state = sessions.get(input.sessionID);
      const unrecorded = state ? turnsAfter(projection.messages, state.cursor) : [];
      const pending = unrecorded.at(-1);
      if (pending?.user.id !== turn.user.id || !pendingBeforeToolUse(pending)) return;
      const project = projection.session.location.directory;
      const scopeRoot = scopeRoots.get(resolve(project));
      try {
        await state.startInFlight;
        if (unrecorded.some((item) => item.final)) {
          // Verify earlier completed output before the next turn can overwrite it.
          const start = projection.messages.findIndex((message) => message.id === pending.user.id);
          await captureProjection(ctx, { ...projection, messages: projection.messages.slice(0, start) }, state, { scopeRoot });
        }
        if (!state.excluded.has(pending.user.id) && !state.pendingSeen.has(`${pending.user.id}/pending`)) {
          // A fast provider can write an artifact before the async start event is handled.
          await recordUser(project, input.sessionID, pending, scopeRoot, state, input.model);
        }
      } catch {
        // Learning observation failures must leave the native request available.
      }
    });
    const beforeRead = await ctx.tool.hook('execute.before', async (input) => {
      if (!possibleSkillRead(input.tool, input.input)) return;
      const state = sessions.get(input.sessionID);
      const { id, messageID, tool } = input;
      if (!state || typeof messageID !== 'string' || typeof id !== 'string' || !id || id.length > 256) return;
      try {
        const projection = await inspectSession(input.sessionID);
        if (!projection) return;
        const pending = turnsAfter(projection.messages, state.cursor).filter((candidate) => !candidate.final);
        const turn = pending.find((candidate) => candidate.segment.some((message) => message.id === input.messageID))
          ?? pending.find((candidate) => candidate.user.id === confirmedTurns.get(input.sessionID));
        if (!turn || state.excluded.has(turn.user.id)) return;
        const project = projection.session.location.directory;
        const target = skillReadTarget(tool, input.input);
        const userID = turn.user.id;
        const existing = state.readCalls.get(id);
        if (existing) {
          if (existing.userID !== userID || existing.messageID !== messageID
              || existing.tool !== tool || existing.target !== target) existing.conflict = true;
          return;
        }
        const call = { userID, project, messageID, tool, target, verifiedPaths: new Set() };
        state.readCalls.set(id, call);
        const versions = await inventory(project);
        call.versions = versions;
      } catch {
        // An unavailable snapshot never interferes with the native tool.
      }
    });
    const afterRead = await ctx.tool.hook('execute.after', async (input) => {
      const state = sessions.get(input.sessionID);
      const call = state?.readCalls.get(input.id);
      if (!call) return;
      if (input.status !== 'completed' || input.messageID !== call.messageID || input.tool !== call.tool
          || skillReadTarget(input.tool, input.input) !== call.target) {
        // Keep the conflict for the lifetime of the turn, including a duplicate
        // terminal hook arriving after its successful result.
        call.conflict = true;
        return;
      }
      const fingerprint = skillReadFingerprint(input.result?.content);
      if (call.fingerprint !== undefined && call.fingerprint !== fingerprint) call.conflict = true;
      call.fingerprint = fingerprint;
      if (!call.versions?.length) return;
      try {
        const catalog = input.tool === 'skill'
          ? (await ctx.skill.list({ location: { directory: call.project } })).data : [];
        const versions = await inventory(call.project);
        const evidence = await confirmedSkillRead(input, call.project, catalog, call.versions, versions);
        for (const { path } of evidence) call.verifiedPaths.add(path);
        if (call.evidence && JSON.stringify(call.evidence) !== JSON.stringify(evidence)) call.conflict = true;
        if (evidence.length) call.evidence = evidence;
      } catch {
        // Missing or changed evidence leaves the read unbound.
      }
    });
    const reconcileAll = async () => {
      for (const state of sessions.values()) {
        state.timingAdmissions.clear();
        state.timingUsers.clear();
        state.streamTiming.clear();
      }
      const listed = await listSessions(ctx);
      for (const session of listed) {
        if (!session.id || session.parentID || session.metadata?.skillcraft === true) continue;
        const projection = await inspectSession(session.id);
        if (!projection) continue;
        const state = await ensureSession(projection);
        await captureProjection(ctx, projection, state, {
          scopeRoot: scopeRoots.get(resolve(projection.session.location.directory)),
        });
      }
    };
    void consumeWithReconnect(
      (signal) => ctx.event.subscribe({ types: learningEventTypes, signal }),
      async (event, arrival, currentEvent) => {
        const sessionID = event.data.sessionID;
        const known = sessions.get(sessionID);
        if (collectStreamTiming(currentEvent ? known : undefined, event, arrival)) return;
        if (currentEvent && known && event.type === 'session.inbox.enqueued') {
          // A model hook can record the projected User while this async
          // subscriber is still inspecting the session.
          admitTurnTiming(known, event.data.inboxID, event, arrival);
        }
        const phase = learningEventPhase(event);
        if (!phase) return;
        const projection = await inspectSession(sessionID);
        if (!projection) return;
        const state = await ensureSession(projection, {
          includePending: phase === 'start', admittedID: phase === 'start' ? event.data.inboxID : undefined,
        });
        const terminalTiming = phase === 'start' ? undefined
          : nativeTerminalTiming(state, turnsAfter(projection.messages, state.cursor), event, arrival);
        if (phase === 'abandon') {
          // A persisted final answer or an older, already reconciled turn
          // cannot be abandoned by a late terminal event.
          const confirmed = confirmedTurns.get(sessionID);
          const pending = turnsAfter(projection.messages, state.cursor).filter((turn) => !turn.final);
          const active = pending.filter((turn) => turn.failed || turn.segment.some((message) => message.type === 'assistant'));
          const current = confirmed ? pending.find((turn) => turn.user.id === confirmed)
            : active.length === 1 ? active[0] : undefined;
          if (current) {
            if (!state.abandoned.has(current.user.id)) {
              state.abandoned.set(current.user.id, false);
              state.abandonReasons.set(current.user.id, event.type === 'session.execution.interrupted'
                ? 'OpenCode execution was interrupted.' : 'OpenCode execution failed.');
            }
            await captureProjection(ctx, projection, state, {
              terminal: true,
              terminalTiming,
              scopeRoot: scopeRoots.get(resolve(projection.session.location.directory)),
            });
            confirmedTurns.delete(sessionID);
            if (confirmed) {
              const turnKey = `${sessionID}\0${confirmed}`;
              modelsByTurn.delete(turnKey);
              bootstrapAttempted.delete(turnKey);
            }
          }
          return;
        }
        if (phase === 'start') {
          // A user enqueue can precede projection of that message. Keep its exact
          // inbox ID before model resolution can observe the first User receipt.
          const admittedID = event.type === 'session.inbox.enqueued' ? event.data.inboxID
            : confirmedNewUserTurn(projection.messages, state.cursor, event.data.inboxID);
          if (currentEvent) admitTurnTiming(state, admittedID, event, arrival);
          state.startInFlight = rememberStart(projection, state, event, () => readMessages(sessionID));
          try {
            await state.startInFlight;
          } finally {
            delete state.startInFlight;
          }
          const userID = confirmedNewUserTurn(projection.messages, state.cursor, event.data.inboxID);
          if (userID) {
            confirmedTurns.set(sessionID, userID);
            const model = modelsByTurn.get(`${sessionID}\0${userID}`);
            await maybeBootstrap(sessionID, userID, model);
          }
          const current = selectTurn(projection.messages);
          if (current && !current.final) await captureProjection(ctx, projection, state, {
            scopeRoot: scopeRoots.get(resolve(projection.session.location.directory)),
          });
        } else {
          const userID = confirmedTurns.get(sessionID);
          confirmedTurns.delete(sessionID);
          if (userID) {
            const turnKey = `${sessionID}\0${userID}`;
            modelsByTurn.delete(turnKey);
            bootstrapAttempted.delete(turnKey);
          }
          await captureProjection(ctx, projection, state, {
            terminal: true,
            terminalTiming,
            scopeRoot: scopeRoots.get(resolve(projection.session.location.directory)),
          });
        }
      },
      abort.signal,
      { onConnected: reconcileAll, clock: deliveryClock },
    );
    void checkSchedulerOnStartup().catch(() => {});
    return () => {
      abort.abort();
      void promptRegistration.dispose();
      void modelRegistration.dispose();
      void beforeRead.dispose();
      void afterRead.dispose();
      confirmedTurns.clear();
      modelsByTurn.clear();
      bootstrapAttempted.clear();
      bootstrappedProjects.clear();
      scopeRoots.clear();
    };
  },
});
