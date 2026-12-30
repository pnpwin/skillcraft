import { OpenCode, type ModelRef, type SessionMessageInfo } from '@opencode/client';
import { appendFile, mkdir, readFile, writeFile, realpath, readdir } from 'node:fs/promises';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';
import type { Socket } from 'node:net';
import { addUsage, emptyUsage, Events, isBusy, RequestTiming } from './events.ts';
import { connect, OpenCodeServiceUnavailable } from './connection.ts';
import { DispatchDenied, dispatchChannel, waitForDispatch } from './dispatch.ts';

type Request = {
  schema_version: 1; operation?: 'run' | 'probe' | 'catalog_probe'; directory: string; output: string;
  prompt: string; model: ModelRef | null; agent: string; timeout_seconds: number;
  mode: 'quality' | 'trigger' | 'judge' | 'optimizer';
  skill_id?: string; skill_path?: string; skill_sha256?: string; attach_skill?: boolean;
  permissions: { action: string; resource: string; effect: 'allow' | 'deny' | 'ask' }[];
  controlled: boolean; run_id: string;
  allow_delegation?: boolean; text_only?: boolean;
};
const hash = (s: string) => createHash('sha256').update(s).digest('hex');
async function json(file: string, value: unknown) {
  await writeFile(file, JSON.stringify(value, null, 2) + '\n');
}
async function exists(file: string) {
  try { await realpath(file); return true; } catch { return false; }
}

type Client = ReturnType<typeof OpenCode.make>;
async function descendants(client: Client, sessionID: string) {
  const result: Awaited<ReturnType<Client['session']['list']>>['data'] = [];
  const seen = new Set([sessionID]);
  const visit = async (parentID: string) => {
    let cursor: string | undefined;
    do {
      const page = await client.session.list({ parentID, ...(cursor ? { cursor } : {}) });
      for (const child of page.data) {
        if (seen.has(child.id)) continue;
        seen.add(child.id); result.push(child); await visit(child.id);
      }
      cursor = page.cursor.next ?? undefined;
    } while (cursor);
  };
  await visit(sessionID);
  return result;
}
async function messages(client: Client, sessionID: string): Promise<SessionMessageInfo[]> {
  const all: SessionMessageInfo[] = [];
  let cursor: string | undefined;
  const seen = new Set<string>();
  do {
    const page = await client.message.list({ sessionID, limit: 100, ...(cursor ? { cursor } : { order: 'asc' as const }) }, { signal: AbortSignal.timeout(15000) });
    all.push(...page.data);
    cursor = page.cursor.next ?? undefined;
    if (cursor && seen.has(cursor)) throw Error('Repeated message cursor');
    if (cursor) seen.add(cursor);
  } while (cursor);
  return all;
}

async function audit(client: Client, r: Request) {
  const location = { directory: r.directory };
  if (r.operation === 'catalog_probe') {
    // Publication probes use a disposable server/profile and allowlisted
    // built-ins only; wait for that isolated native registry before validation.
    const readyDeadline = Date.now() + 15000;
    let skills = await client.skill.list({ location });
    let plugins = await client.plugin.list({ location });
    let matches = skills.data.filter(s => s.id === r.skill_id);
    while (!matches.length && Date.now() < readyDeadline) {
      await delay(150);
      [skills, plugins] = await Promise.all([client.skill.list({ location }), client.plugin.list({ location })]);
      matches = skills.data.filter(s => s.id === r.skill_id);
    }
    if (plugins.data.some(plugin => plugin.source.type !== 'builtin')) throw Error('Unexpected non-builtin plugin in isolated catalog profile');
    if (matches.length !== 1) throw Error(`Candidate missing or ambiguous in skill catalog (${matches.length} matching entries; ${skills.data.length} listed)`);
    const candidate = matches[0]!;
    if (!r.skill_path || await realpath(candidate.path) !== await realpath(r.skill_path)) throw Error('Candidate missing or shadowed in skill catalog');
    if (hash(await readFile(candidate.path, 'utf8')) !== r.skill_sha256) throw Error('Candidate snapshot hash mismatch');
    return { catalog: 'skill.list', candidate: { id: candidate.id, path: candidate.path,
      realpath: await realpath(candidate.path), description: candidate.description, autoinvoke: candidate.autoinvoke },
      plugins: plugins.data.map(plugin => plugin.id).sort(),
      configuration_sources: ['isolated project config', 'disposable profile'] };
  }
  // Location plugin activation is asynchronous; an initial empty catalog is not authoritative.
  const readyDeadline = Date.now() + 15000;
  while (true) {
    const registry = await client.skill.list({ location });
    const plugins = await client.plugin.list({ location });
    if (plugins.data.length && registry.data.some(s => s.id === 'opencode') && (!r.skill_path || registry.data.some(s => s.id === r.skill_id))) break;
    if (Date.now() >= readyDeadline) throw Error('Location registry did not activate or candidate is missing');
    await delay(150);
  }
  const [skills, config, plugins] = await Promise.all([
    client.skill.list({ location }), client.config.get({ location }), client.plugin.list({ location }),
  ]);
  const candidate = skills.data.find(s => s.id === r.skill_id);
  if (r.text_only && r.skill_id && skills.data.some(s => s.path !== `skill://${s.id}/SKILL.md`)) {
    throw Error('A text-only comparison requires a catalog without file-backed skills');
  }
  if (r.skill_path) {
    if (!candidate || await realpath(candidate.path) !== await realpath(r.skill_path)) throw Error('Candidate missing or shadowed in skill catalog');
    if (hash(await readFile(candidate.path, 'utf8')) !== r.skill_sha256) throw Error('Candidate snapshot hash mismatch');
    if (r.mode === 'trigger' && (candidate.autoinvoke === false || !candidate.description)) throw Error('Candidate is not advertised');
  } else if (candidate) throw Error('Baseline candidate leaked through another source');
  const concerns: string[] = [];
  for (const entry of config) {
    if (entry.type === 'document') {
      if (entry.path === path.join(r.directory, '.opencode', 'opencode.json')) continue;
      const keys = Object.keys(entry.info).filter(k => !['$schema', 'providers', 'model', 'update', 'username'].includes(k));
      if (keys.length) concerns.push(`External config affects evaluation: ${entry.path ?? 'inline'} (${keys.join(', ')})`);
    } else {
      for (const name of ['AGENTS.md', 'agents', 'plugins', 'commands']) {
        const p = path.join(entry.path, name);
        if (await exists(p)) {
          if (name === 'AGENTS.md' || (await readdir(p)).length) concerns.push(`External instruction/extension source: ${p}`);
        }
      }
    }
  }
  for (let p = r.directory; ; p = path.dirname(p)) {
    if (await exists(path.join(p, 'AGENTS.md'))) concerns.push(`Inherited AGENTS.md: ${p}`);
    if (path.dirname(p) === p) break;
  }
  for (const plugin of plugins.data) {
    if (plugin.source.type !== 'builtin') concerns.push(`External plugin: ${plugin.id ?? 'unnamed'}`);
    if (plugin.state.status === 'failed') concerns.push(`Failed plugin: ${plugin.id ?? 'unnamed'}`);
  }
  const background = skills.data.filter(s => s.id !== r.skill_id).map(s => ({ id: s.id, hash: hash(s.content), autoinvoke: s.autoinvoke })).sort((a, b) => a.id.localeCompare(b.id));
  const configuration_fingerprint = hash(JSON.stringify(config.filter(e => e.type === 'document' && e.path !== path.join(r.directory, '.opencode', 'opencode.json'))));
  if (r.controlled && concerns.length) throw Error(`Isolation preflight failed: ${concerns.join('; ')}`);
  return { controlled: r.controlled && !concerns.length, concerns, background, configuration_fingerprint, candidate: candidate ? { id: candidate.id, path: candidate.path, description: candidate.description, autoinvoke: candidate.autoinvoke } : null,
    plugins: plugins.data.map(p => p.id).sort(), configuration_sources: config.map(e => ({ type: e.type, path: e.path })) };
}

async function cancel(client: Client, sessionID: string) {
  const actions: unknown[] = [];
  // The default profile denies delegation; opt-in profiles may create owned workers.
  const visit = async (id: string) => {
    let cursor: string | undefined;
    do {
      const children = await client.session.list({ parentID: id, ...(cursor ? { cursor } : {}) });
      for (const child of children.data) await visit(child.id);
      cursor = children.cursor.next ?? undefined;
    } while (cursor);
    actions.push(await client.session.interrupt({ sessionID: id, resume: false }, { signal: AbortSignal.timeout(10000) }));
  };
  await visit(sessionID);
  const jobs = await client.experimental.job.list({ sessionID, descendants: true });
  for (const job of jobs) {
    if (job.status !== 'running') continue;
    if (job.kind === 'shell') {
      const owner = await client.session.get({ sessionID: job.sessionID });
      await client.shell.remove({ id: job.shellID, location: { directory: owner.location.directory } });
    }
    if (job.kind === 'subagent') await client.session.interrupt({ sessionID: job.childSessionID, resume: false });
  }
  // Stop requests settle asynchronously; confirm durable job status before reporting.
  const deadline = Date.now() + 5000;
  let remaining = await client.experimental.job.list({ sessionID, descendants: true, status: 'running' });
  while (remaining.length && Date.now() < deadline) {
    await delay(100);
    remaining = await client.experimental.job.list({ sessionID, descendants: true, status: 'running' });
  }
  return { actions, remaining_jobs: remaining.map(j => j.id), complete: remaining.length === 0 };
}

async function run(r: Request, dispatch?: Socket) {
  if (r.schema_version !== 1 || !path.isAbsolute(r.directory) || !path.isAbsolute(r.output)
      || (r.operation !== 'catalog_probe' && !r.model?.id) || !r.agent || !(r.timeout_seconds > 0)) {
    throw Error('Invalid runner request');
  }
  if (r.operation !== undefined && !['run', 'probe', 'catalog_probe'].includes(r.operation)) {
    throw Error('OpenCode operation must be run, probe or catalog_probe');
  }
  if (dispatch && r.operation !== undefined && r.operation !== 'run') {
    throw Error('Learning dispatch is only supported for run');
  }
  await mkdir(r.output, { recursive: true });
  const out = (name: string) => path.join(r.output, name);
  await writeFile(out('events.jsonl'), '');
  const started = Date.now();
  let sessionID: string | undefined;
  let promptID: string | undefined;
  let client: Client | undefined;
  let status = 'preflight_error';
  let errorCode: 'service_unavailable' | 'dispatch_denied' | undefined;
  let error: unknown = null;
  let cancellation: unknown = null;
  let environment: unknown = null;
  let all: SessionMessageInfo[] = [];
  const childUsage: Record<string, Events['executor']> = {};
  let stopped = false;
  const stop = () => { stopped = true; dispatch?.destroy(); };
  process.once('SIGTERM', stop);
  process.once('SIGINT', stop);
  const events = new Events();
  const requestTiming = new RequestTiming();
  try {
    const connection = await connect();
    client = connection.client;
    const info = await client.server.info();
    if (typeof info.version !== 'string' || !info.version.trim()) throw Error('OpenCode did not report its server version');
    const response = await fetch(new URL('/openapi.json', connection.url), { headers: connection.headers, signal: AbortSignal.timeout(15000) });
    if (!response.ok) throw Error(`OpenAPI HTTP ${response.status}`);
    const spec = await response.json() as { paths: Record<string, unknown> };
    for (const endpoint of ['/api/session', '/api/skill', '/api/session/{sessionID}/prompt', '/api/experimental/session/{sessionID}/log', '/api/experimental/job']) {
      if (!spec.paths[endpoint]) throw Error(`Missing endpoint: ${endpoint}`);
    }
    environment = { ...await audit(client, r), server_version: info.version };
    await json(out('environment.json'), { version: info.version, ...environment as object });
    if (r.operation === 'probe' || r.operation === 'catalog_probe') {
      status = 'completed';
    } else {
      if (!r.model) throw Error('Model is required to start a session');
      const session = await client.session.create({ location: { directory: r.directory }, model: r.model, agent: r.agent,
        title: `skill-eval ${r.run_id}`, metadata: { skillcraft: true, run_id: r.run_id }, permissions: r.permissions });
      sessionID = session.id;
      await json(out('session.json'), { session_id: sessionID });
      await client.session.update({ sessionID, archived: true });
      const dispatchWait = dispatch ? await waitForDispatch(dispatch) : 0;
      if (dispatch && stopped) throw Error('Learning dispatch was cancelled');
      requestTiming.start();
      const admitted = await client.session.prompt({ sessionID, text: r.prompt, ...(r.attach_skill ? { skills: [{ id: r.skill_id! }] } : {}) });
      promptID = admitted.id;
      await json(out('session.json'), { session_id: sessionID, prompt_id: promptID });
      status = 'running';
      const deadline = started + r.timeout_seconds * 1000 + dispatchWait;
      let failures = 0;
      while (true) {
        if (stopped || Date.now() >= deadline) {
          const outcome = stopped ? 'cancelled' : 'timeout';
          status = outcome;
          requestTiming.finish(outcome);
          break;
        }
        try {
          // Bounded durable reads reconnect using the exclusive cursor; never rely on live-only subscriptions.
          const pollTimeout = Math.max(1, Math.min(15000, Math.ceil(deadline - Date.now())));
          for await (const event of client.experimental.session.log({ sessionID, after: events.after, follow: false }, { signal: AbortSignal.timeout(pollTimeout) })) {
            const previousSeq = events.after;
            const accepted = events.accept(event);
            if (accepted) requestTiming.observe(event, sessionID);
            if (accepted || (event.type === 'log.synced' && events.after > previousSeq)) await appendFile(out('events.jsonl'), JSON.stringify(event) + '\n');
          }
          failures = 0;
        } catch (e) {
          if (++failures >= 3) throw e;
          await delay(250);
          continue;
        }
        const children = r.allow_delegation ? await descendants(client, sessionID) : [];
        const ownedIDs = [sessionID, ...children.map(c => c.id)];
        const pending = (await Promise.all(ownedIDs.map(id => client!.permission.list({ sessionID: id })))).flat();
        if (pending.length) {
          requestTiming.finish('error');
          for (const p of pending) await client.permission.reply({ sessionID: p.sessionID, requestID: p.id, decision: 'reject', message: 'Non-interactive eval: permission blocked' });
          status = 'permission_blocked'; break;
        }
        const forms = (await Promise.all(ownedIDs.map(id => client!.session.form.list({ sessionID: id })))).flat();
        const waiting = forms;
        if (waiting.length) {
          requestTiming.finish('error');
          for (const f of waiting) await client.session.form.cancel({ sessionID: f.sessionID, formID: f.id });
          status = 'question_blocked'; break;
        }
        all = await messages(client, sessionID);
        events.reconcile(all, sessionID);
        if (events.outcome) {
          const inbox = await client.session.inbox.list({ sessionID });
          const jobs = await client.experimental.job.list({ sessionID, descendants: true, status: 'running' });
          if (inbox.length === 0 && jobs.length === 0 && !children.some(c => isBusy(c.time))) {
            all = await messages(client, sessionID);
            if (!all.some(m => m.type === 'user' && m.id === promptID)) throw Error('Prompt not found in completed session');
            status = events.policyBlocked ? 'permission_blocked' : events.outcome;
            error = events.error;
            requestTiming.finish(status === 'completed' ? 'completed' : status === 'interrupted' ? 'cancelled' : 'error');
            break;
          }
        }
        await delay(300);
      }
      if (status !== 'completed') cancellation = await cancel(client, sessionID);
      all = await messages(client, sessionID);
      events.reconcile(all, sessionID);
      if (r.text_only && events.calls.size) {
        status = 'permission_blocked'; error = 'Text-only OpenCode turn attempted a tool call';
      }
      if (r.attach_skill && status === 'completed' && !all.some(m => (m.type === 'skill' && m.skill === r.skill_id) || (m.type === 'user' && m.skills?.some(s => s.id === r.skill_id)))) {
        status = 'attachment_error'; error = 'Native skill attachment not confirmed';
      }
      const instructions = await client.experimental.session.instructions.entry.list({ sessionID });
      await json(out('instructions.json'), instructions);
    }
  } catch (e) {
    requestTiming.finish(stopped ? 'cancelled' : 'error');
    error = e instanceof Error ? e.message : String(e);
    if (e instanceof OpenCodeServiceUnavailable) errorCode = 'service_unavailable';
    if (e instanceof DispatchDenied) errorCode = 'dispatch_denied';
    if (status === 'running' || status === 'completed') status = 'transport_error';
    if (client && sessionID) {
      try { cancellation = await cancel(client, sessionID); } catch (e) { cancellation = { complete: false, error: String(e) }; }
      try { all = await messages(client, sessionID); } catch { /* Keep already captured transcript. */ }
    }
  } finally {
    process.removeListener('SIGTERM', stop); process.removeListener('SIGINT', stop);
  }
  if (r.allow_delegation && client && sessionID) {
    try {
      for (const child of await descendants(client, sessionID)) {
        const projected = await messages(client, child.id);
        const childEvents = new Events(); childEvents.reconcile(projected, child.id);
        childUsage[child.id] = childEvents.executor;
        await mkdir(out('children'), { recursive: true });
        await json(out(`children/${child.id}.json`), { session: child, messages: projected, usage: childEvents.executor });
      }
    } catch (e) { status = 'transport_error'; error = `Child evidence collection failed: ${String(e)}`; }
  }
  const family = [events.executor, ...Object.values(childUsage)];
  const executor = family.every(u => u !== null) ? family.reduce(addUsage, emptyUsage()) : null;
  const lastAssistant = all.filter(m => m.type === 'assistant').at(-1);
  const texts = lastAssistant?.content.filter(p => p.type === 'text').map(p => p.text) ?? [];
  await json(out('messages.json'), all);
  // An unsubmitted session may leave diagnostics, never a placeholder answer.
  const submitted = !dispatch || requestTiming.report() !== null;
  if (submitted) await writeFile(out('response.txt'), texts.join('\n\n'));
  await writeFile(out('transcript.md'), `## Eval Prompt\n\n${r.prompt}\n\n## Messages\n\n` + all.map(m => `### ${m.type}\n\n\`\`\`json\n${JSON.stringify(m, null, 2)}\n\`\`\``).join('\n\n'));
  if (submitted) await json(out('usage.json'), { schema_version: 1, executor, root_executor: events.executor, child_executors: childUsage,
    maintenance: events.maintenance, role: r.mode,
    projection_fallback: events.projectionFallback, maintenance_complete: !events.projectionFallback });
  await json(out('timing.json'), { total_duration_seconds: (Date.now() - started) / 1000, request: requestTiming.report() });
  const result = { schema_version: 1, run_id: r.run_id, status, session_id: sessionID ?? null, prompt_id: promptID ?? null,
    triggered: events.triggered(r.skill_id, status === 'completed'), attached: r.attach_skill === true && status === 'completed',
    error, error_code: errorCode, cancellation, last_seq: events.after, model: r.model, agent: r.agent, mode: r.mode, environment };
  await json(out('run.json'), result);
  console.log(JSON.stringify(result));
  process.exitCode = status === 'completed' ? 0 : 1;
}

let dispatch: Socket | undefined;
try {
  const [file, ...args] = process.argv.slice(2);
  if (!file || file.startsWith('--')) throw Error('Usage: tsx src/main.ts /absolute/request.json');
  dispatch = dispatchChannel(args);
  await run(JSON.parse(await readFile(file, 'utf8')), dispatch);
} catch (e) {
  console.error(e instanceof Error ? e.message : String(e));
  process.exitCode = 2;
} finally {
  dispatch?.destroy();
}
