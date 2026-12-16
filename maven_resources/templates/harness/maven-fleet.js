// Installed by the reviewed MAVEN harness transaction. No cloud access or session enrollment.
import { createHash, randomUUID } from 'node:crypto';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';

/*__MAVEN_FLEET_CLEANUP__*/

const BIN = __MAVEN_FLEET_BIN__;
const terminal = process.env.HC_TERMINAL_ID;
const profile = process.env.OMP_PROFILE || process.env.PI_PROFILE || 'default';
const home = BIN.endsWith('/venv/bin/maven-fleet') ? path.resolve(path.dirname(BIN), '../..') : process.env.MAVEN_HOME;
const agentNotice = /^\s*(?:<hc\b|\[collective\]|\[agent via (?:herdr|collective)\b|<irc\b|\[MAVEN[- ](?:Team|Fleet)\b)/i;
const intake = 'maven_fleet_intake';
const promptDigest = text => createHash('sha256').update(text).digest('hex');
const intakeReminder = `Prepare the marked delegation with ${intake} before starting any delegated work. Use only the original request; do not include identifiers in owner-facing messages.`;

function marker(input) {
  const text = input.trim();
  if (agentNotice.test(text)) return;
  const prefix = /^\/fleet(?:\s+|$)/.test(text);
  const suffix = /(?:^|\s+)\/fleet(?:\s+(config))?$/.exec(text);
  if (!prefix && !suffix) return;
  let prompt = suffix ? text.slice(0, suffix.index).trim() : text;
  if (prefix) prompt = prompt.replace(/^\/fleet(?:\s+|$)/, '');
  return {prompt, configure:!prompt || !!suffix?.[1]};
}

const pretty = value => value.replace(/[-_]+/g, ' ').replace(/\b[a-z]/g, c => c.toUpperCase());
function workerLabel(x) {
  if (!x.model) return x.label;
  const model = x.model.split('/').pop().replace(/-(low|medium|high|xhigh|max)$/i,
    (suffix, level) => level.toLowerCase() === x.effort ? '' : suffix);
  const source = x.harness === 'agy' ? (x.pool === 'ultra-partner' ? 'Antigravity · Ultra partner' : 'Antigravity · Ultra')
    : x.pool === 'pilot' ? 'OMP · Gemini pilot' : 'OMP';
  const name = pretty(model).replace(/^Gpt\b/, 'GPT');
  return `${name} · ${x.effort ? pretty(x.effort) : 'Fixed'} · ${source}`;
}
const harnesses = new Map([['omp','OMP'], ['agy','Antigravity (agy)']]);
const settingsRequest = '00000000-0000-0000-0000-000000000000';
function modelLabel(x) {
  const provider = x.harness === 'agy' ? (x.pool === 'ultra-partner' ? 'Ultra partner' : 'Ultra') :
    ({'openai-codex':'OpenAI', anthropic:'Claude', 'google-ai-ultra':'Gemini pilot'}[x.provider] || x.provider);
  const model = x.harness === 'agy' ? workerLabel(x).split(' · ')[0] : x.model.split('/').slice(1).join('/') || x.model;
  return `${provider} · ${model}`;
}

// No shell interpolation. A timeout is an unknown outcome, never permission to replay.
function invoke(instance, args, input = '', stillCurrent) {
  return new Promise(resolve => {
    const env = {...process.env, MAVEN_HOME: home,
      PATH: [path.dirname(BIN), path.join(os.homedir(), '.local/bin'), process.env.PATH].filter(Boolean).join(':'),
      MAVEN_FLEET_PID: String(process.pid), MAVEN_FLEET_INSTANCE: instance};
    const stdio = ['pipe', 'pipe', 'ignore'];
    const cleanup = stillCurrent && typeof attachCleanup === 'function';
    if (cleanup) {
      env.MAVEN_FLEET_CLEANUP_FD = '3';
      stdio.push('pipe');
    } else delete env.MAVEN_FLEET_CLEANUP_FD;
    const proc = spawn(BIN, args, {env, stdio, timeout:30000});
    if (cleanup) attachCleanup(proc, args, stillCurrent);
    const unknown = {status:'unknown', next_action:'Inspect the original request in maven-fleet queue. Do not repeat it.'};
    let output = '';
    proc.on('error', () => resolve(unknown));
    proc.stdin.on('error', () => resolve(unknown));
    proc.stdout.setEncoding('utf8');
    proc.stdout.on('data', data => { if (output.length <= 1048576) output += data; });
    proc.on('close', code => {
      try {
        const doc = JSON.parse(output);
        if ((code === 0 || code === 2) && typeof doc?.status === 'string') return resolve(doc);
      } catch { /* never relay subprocess diagnostics or raw inputs */ }
      resolve(unknown);
    });
    proc.stdin.end(input);
  });
}

// One challenge listener per native TUI. No prompt, message or command execution on this socket.
async function listen(snapshot) {
  const key = createHash('sha256').update(fs.realpathSync(os.homedir())).digest('hex').slice(0,24);
  const dir = `/tmp/maven-fleet-${process.getuid()}-${key}`;
  fs.mkdirSync(dir, {recursive:true, mode:0o700});
  const info = fs.lstatSync(dir);
  if (!info.isDirectory() || info.uid !== process.getuid() || (info.mode & 0o077)) throw Error('Unsafe directory');
  const socket = path.join(dir, `${process.pid}.sock`);
  // A reused PID cannot have a live predecessor. Never remove a different kind of file.
  const prior = fs.lstatSync(socket, {throwIfNoEntry:false});
  if (prior?.isSocket() && prior.uid === process.getuid()) fs.unlinkSync(socket);
  const server = net.createServer(conn => {
    conn.setTimeout(1500, () => conn.destroy());
    conn.on('error', () => conn.destroy());
    let data = '';
    conn.on('data', part => {
      data += part.toString('ascii');
      if (data.length > 65) return conn.destroy();
      if (data.length !== 65) return;
      const current = snapshot();
      if (!current || !/^[0-9a-f]{64}\n$/.test(data)) return conn.destroy();
      conn.end(JSON.stringify({...current, nonce:data.slice(0,64)}) + '\n');
    });
  });
  await new Promise((resolve, reject) => server.once('error', reject).listen(socket, resolve));
  server.unref();
  return server;
}

function receipt(doc) {
  // Request correlations belong to the extension, not the visible tool log.
  const {request_id, original_request_id, prompt_digest, ...result} = doc;
  return {content:[{type:'text', text:JSON.stringify(result)}], details:result};
}

function handback(items) {
  const lines = items.map(x => {
    const target = `${x.assignment_id} session ${x.session_id} ${x.terminal} directory ${JSON.stringify(x.directory)}`;
    const request = x.request_id ? ` request ${x.request_id}` : '';
    const peer = x.harness !== 'agy' && x.status === 'exit_requested' && x.peer ? ` Verified peer: ${x.peer}.` : '';
    return `${x.harness || 'omp'} ${target}: ${x.status}${request}.${peer} ${x.next_action}`;
  });
  if (items.some(x => x.harness !== 'agy'))
    lines.push('omp only: for exit_requested, check the original worker route. If not already relayed, use peer_send with exactly "Confirm exit request UUID." substituting the exit request ID. Wait for ready-to-exit --nothing-pending, check holds, focus and dialogs, then run the exit helper yourself; it types /exit through Herdr keys. Only the exact stopped omp session can be cleaned up via the SDK after review.');
  if (items.some(x => x.harness === 'agy'))
    lines.push('agy only: for exit_requested, use maven-fleet exit --directory DIR --notify REQUEST once to ask the verified worker for readiness via Herdr. Check exit --status; delivery is not readiness. After fresh readiness, no holds and no dialog, run maven-fleet exit --directory DIR --request-id REQUEST --confirm-no-dialog --confirm-no-hold yourself; it types /exit through Herdr keys. Do not use omp commands. Require independent native readback before confirming agy cleanup.');
  return `MAVEN Fleet: task completion is not worker closure. Handle these outstanding handbacks one at a time before declaring completion, or report the exact blocker:
${lines.join('\n')}
Never repeat an uncertain send or replace a request. Wait for worker confirmation and check maven-fleet exit --status before exit; verify finished, then run maven-fleet close once and review only exceptions. Send every keystroke Herdr can deliver yourself; never ask the owner to type it. Stop on pending work, holds or uncertainty.`;
}

export default function fleet(pi) {
  if (!/^t[0-9a-z]+$/.test(terminal || '')) return;
  let active, server, opening, revision = 0;
  const current = ctx => active && ctx.agent.kind === 'main' && ctx.sessionManager.getSessionId() === active.session;
  const live = a => active === a && current(a.ctx);
  const snapshot = () => {
    const a = active;
    if (!a || !current(a.ctx)) return null;
    const file = a.ctx.sessionManager.getSessionFile?.();
    if (!file) return null;
    const doc = {pid:process.pid, instance:a.instance, session_id:a.session, session_file:file, terminal,
      profile, cwd:a.ctx.cwd, role:a.role, requests:[...a.requests.keys()], choices:a.choices};
    if (a.role === 'worker') {
      // Read at challenge time: /model can change both fields after session_start.
      const model = a.ctx.models ? a.ctx.models.current() : a.ctx.model;
      if (model) {
        doc.model = {provider:model.provider, id:model.id, effort:model.reasoning === false ? null : pi.getThinkingLevel?.() ?? undefined};
        // Only the serving account's native scope digest, never auth storage
        // or raw account data. Missing evidence cannot qualify OAuth traffic.
        const manager = a.ctx.sessionManager;
        const pin = typeof manager.getCredentialPins === 'function'
          ? manager.getCredentialPins().get(model.provider)
          : manager.getBranch?.().findLast(x => x.type === 'credential_pin' && x.provider === model.provider);
        if (pin && /^[0-9a-f]{64}$/.test(pin.hash)) doc.account_sha256 = pin.hash;
      }
    }
    return doc;
  };
  function leave() {
    revision++;
    if (active?.timer) active.ctx.clearTimer(active.timer);
    active?.stop.abort();
    active = undefined;
  }
  // A completed task is durable; neither a classified approval nor a tool's
  // input proves it. Always have the CLI read back the current bound record.
  function deferred(a) {
    return a.requests.size || a.approvals.size || a.ctx.hasPendingMessages?.();
  }
  function supervision(a, args) {
    return invoke(a.instance, args, '', () => live(a) && a.role === 'leader' && !deferred(a) && !a.dialog);
  }
  async function supervise(a) {
    if (deferred(a)) return;
    const result = await supervision(a, ['supervise', ...a.args]);
    if (active !== a || !current(a.ctx) || deferred(a)) return;
    if (!Array.isArray(result.closeouts)) {
      schedule(a, 15000);
      return 'MAVEN Fleet: handback check unavailable. Inspect maven-fleet supervise from this leader before claiming worker closure. Do not replay an exit.';
    }
    return result.closeouts.length ? handback(result.closeouts) : undefined;
  }
  // Persist only the fingerprint of the current exception set. No case
  // contents, commands or identifiers belong in owner notifications.
  function notifyRecovery(a, result) {
    const issues = new Map();
    if (!Array.isArray(result.items)) issues.set('recovery', 'unavailable');
    else {
      for (const item of result.items) {
        if (item.attention || (item.state !== 'awaiting_start' && ['hold','unknown','launch_failed','blocked','conflict'].includes(item.status)))
          issues.set(item.assignment_id, `${item.terminal || 'Worker'}: ${item.attention || item.next_action || 'Inspect the original assignment.'}`);
      }
      for (const item of result.closeouts || []) {
        issues.delete(item.assignment_id);
        if (['hold','blocked','incomplete','cleanup_pending'].includes(item.status) ||
            (item.harness === 'agy' && ['exit_requested','ready_to_exit'].includes(item.status)))
          issues.set(item.assignment_id, `${item.terminal || 'Worker'}: ${item.harness === 'agy' && ['exit_requested','ready_to_exit'].includes(item.status)
            ? 'Review the Antigravity tab before exit.' : 'Handback paused. Check the original review and holds.'}`);
      }
    }
    const hash = data => createHash('sha256').update(JSON.stringify(data)).digest('hex');
    const key = issues.size ? hash([...issues].sort()) : '';
    if (key === a.notice) return;
    const file = path.join(home || os.homedir(), 'runtime', `fleet-notice-${hash([a.root,profile,a.session])}`);
    let previous = a.notice;
    try {
      if (previous === undefined && fs.existsSync(file)) previous = fs.readFileSync(file, 'utf8');
      if (key !== (previous || '')) {
        const tmp = `${file}.${randomUUID()}`;
        fs.writeFileSync(tmp, key, {flag:'wx', mode:0o600});
        fs.renameSync(tmp, file);
      }
    } catch { /* A read-only installation still suppresses repeats in this process. */ }
    a.notice = key;
    if (!key || key === previous) return;
    const message = issues.has('recovery') ? 'Worker status unavailable. Check the original terminal.'
      : [...issues.values()].join('\n');
    a.ctx.ui.notify(message, 'warning');
  }
  function schedule(a, delay) {
    if (active !== a || a.role !== 'leader' || a.timer) return;
    a.timer = a.ctx.setTimeout(async () => {
      a.timer = undefined;
      if (active !== a || !current(a.ctx)) return;
      if (a.recovering) return schedule(a, 1000);
      a.recovering = true;
      const launchesOnly = deferred(a) || a.ctx.isIdle?.() === false;
      const result = await supervision(a, ['recover', ...a.args, ...(launchesOnly ? ['--launch-only'] : [])]);
      a.recovering = false;
      if (active !== a || !current(a.ctx)) return;
      if (!launchesOnly && !deferred(a)) notifyRecovery(a, result);
      if (!Array.isArray(result.items)) return schedule(a, 15000);
      if (result.pending) schedule(a, result.items.some(x => x.state === 'awaiting_start') ? 1000 : 15000);
    }, delay);
  }
  async function enter(_event, ctx) {
    if (ctx.agent.kind !== 'main' || ctx.mode !== 'tui') return;
    leave();
    const rev = revision, session = ctx.sessionManager.getSessionId(), instance = randomUUID();
    const identity = await invoke(instance, ['identify','--cwd',ctx.cwd,'--session',session]);
    if (rev !== revision || session !== ctx.sessionManager.getSessionId()) return;
    if (identity.status !== 'enrolled') return;
    const a = {ctx, instance, session, root:identity.root, role:identity.role, args:['--cwd',identity.root,'--session',session],
      inputs:[], requests:new Map(), batch:new Set(), approvals:new Set(), stop:new AbortController(), choices:[]};
    active = a;
    try {
      opening ??= listen(snapshot);
      server = await opening;
    } catch {
      opening = undefined;
      if (active === a) leave();
      return;
    }
    schedule(a, 100);
  }
  for (const name of ['session_start','session_switch','session_branch','session_tree','session_clear']) pi.on(name, enter);
  pi.on('session_shutdown', (_event,ctx) => {
    if (ctx.agent.kind !== 'main') return;
    leave();
    server?.close();
    opening = server = undefined;
  });
  function announce(a, item) {
    const state = item.state || item.status;
    if (item.followup) return a.ctx.ui.notify('Already assigned. The additional instructions were not sent.', 'warning');
    if (item.stale) return a.ctx.ui.notify('Choices changed. Reopen /fleet-pending.', 'warning');
    if (state === 'awaiting_selection') return;
    if (state === 'awaiting_brief')
      return a.ctx.ui.notify('Brief not submitted. Resume or cancel with /fleet-pending.', 'info');
    const message = {ready:'Worker ready.', queued:'Worker queued.', awaiting_start:'Starting worker…',
      cancelled:'Assignment cancelled.', launching:'Starting worker…'}[state];
    a.ctx.ui.notify(message || item.attention || 'Worker not confirmed. Check the original assignment.', message ? 'info' : 'warning');
  }

  // A transport failure can follow a committed decision. Inspect once, outside the
  // proof window. Neither a readback nor a background recover ever opens a dialog.
  async function outcome(a, request, result, notify) {
    if (!result.state && result.status === 'unknown' && live(a)) {
      const saved = await invoke(a.instance, ['queue',...a.args,'--request',request]);
      result = saved.request_id === request ? saved : {...result, request_id:request};
      notify = true;
    }
    if (result.original_request_id || result.followup) {
      const next = result.state === 'awaiting_selection' ? 'Use /fleet-pending for the original brief.' :
        'Inspect the original assignment before any follow-up.';
      result = {...result, followup:true, next_action:`Existing assignment. The additional brief was not sent or applied. ${next}`};
    } else if (result.stale) {
      result = {...result, next_action:'The offer changed. No choice applied. Reopen /fleet-pending.'};
    }
    if (live(a)) {
      if (notify) announce(a, result);
      if (result.state !== 'awaiting_selection' && (result.pending || result.state === 'awaiting_start')) {
        if (a.timer) a.ctx.clearTimer(a.timer);
        a.timer = undefined;
        schedule(a, 500);
      }
    }
    if (result.state !== 'awaiting_selection') return result;
    // The owner sees the offer; the agent only needs the durable disposition.
    return {status:result.status, state:result.state, request_id:result.original_request_id || result.request_id, assignment_id:result.assignment_id,
      ...(result.followup ? {followup:true} : {}), ...(result.stale ? {stale:true} : {}),
      next_action:result.followup || result.stale ? result.next_action :
        'Await the owner’s native Fleet choice. Do not retry, select a worker or do this work inline.'};
  }

  // Hold the dialog slot through submission, so two concurrent tools can never
  // present overlapping questions or publish two choices on the same challenge.
  async function serialized(a, fn) {
    const previous = a.dialog;
    let release;
    const slot = a.dialog = new Promise(resolve => { release = resolve; });
    try {
      if (previous) await previous;
      if (live(a)) return await fn();
    } finally {
      if (a.dialog === slot) a.dialog = undefined;
      release();
    }
  }
  function validRevision(value) {
    return Number.isSafeInteger(value) && value > 0 && value <= 2 ** 52;
  }
  function offer(item, request) {
    return item.state === 'awaiting_selection' && item.request_id === request && !item.original_request_id &&
      !item.duplicate_request && validRevision(item.revision) && Array.isArray(item.options);
  }
  async function decide(a, request, revision, preset, args) {
    a.choices.push({request,revision,preset});
    try {
      return await invoke(a.instance, args);
    } finally {
      a.choices.length = 0;
    }
  }
  const available = a => live(a) && !a.approvals.size && !a.stop.signal.aborted;
  async function select(a, title, labels) {
    if (!available(a)) return;
    const answer = await a.ctx.ui.select(title, labels, {signal:a.stop.signal});
    if (available(a) && labels.includes(answer)) return answer;
  }
  async function configure(a, current) {
    const names = [...harnesses.keys()];
    if (current?.harness === 'agy') names.reverse();
    const name = await select(a, 'Fleet · 1/3 · Harness', names.map(k => harnesses.get(k)));
    if (!name) return;
    const harness = names.find(k => harnesses.get(k) === name);
    const args = ['settings', ...a.args, '--harness', harness];
    const result = await invoke(a.instance, args);
    if (!available(a)) return;
    const excluded = result.unavailable || [];
    if (!validRevision(result.revision) || !result.options?.length && !excluded.length) {
      a.ctx.ui.notify(result.reason || result.next_action || `No available models for ${name}. Check your sign-in.`, 'warning');
      return;
    }
    const models = new Map();
    for (const x of result.options) {
      const key = JSON.stringify([modelLabel(x), x.account, x.provider, x.pool]);
      if (!models.has(key)) models.set(key, []);
      models.get(key).push(x);
    }
    const groups = [...models.values()];
    const first = xs => xs.some(x => x.id === current?.id || current && x.harness === current.harness &&
      x.provider === current.provider && x.model === current.model && x.effort === current.effort) ? -1 : 0;
    groups.sort((a,b) => first(a) - first(b));
    const labels = groups.map(([x]) => modelLabel(x) + (x.account && !['personal','signed-in'].includes(x.account) ? ` · ${x.account}` : ''));
    const disambiguate = (labels, rows) => {
      const counts = new Map();
      for (const label of labels) counts.set(label, (counts.get(label) || 0) + 1);
      return labels.map((label,i) => counts.get(label) === 1 ? label : `${label} · ${rows[i].id}`);
    };
    const namesForModels = disambiguate(labels, groups.map(xs => xs[0]));
    const missing = excluded.map(x => {
      const level = x.effort && !x.model?.endsWith(`-${x.effort}`) ? ` · ${pretty(x.effort)}` : '';
      return `${x.model || x.label}${level} — ${x.reason}`;
    });
    const menu = missing.length ? [...namesForModels, ...missing.map(x => `Unavailable · ${x}`)] : namesForModels;
    let levels;
    while (!levels) {
      const selected = await select(a, 'Fleet · 2/3 · Model', menu);
      if (!selected) return;
      const index = menu.indexOf(selected);
      levels = groups[index];
      if (!levels) {
        a.ctx.ui.notify(missing[index - groups.length], 'info');
        if (!groups.length) return;
      }
    }
    levels.sort((a,b) => first([a]) - first([b]));
    const choices = disambiguate(levels.map(x => x.effort ? pretty(x.effort) : 'Fixed'), levels);
    const level = choices.length === 1 && !levels[0].effort ? choices[0] :
      await select(a, 'Fleet · 3/3 · Thinking level', choices);
    if (!level) return;
    const preset = levels[choices.indexOf(level)].id;
    const saved = await decide(a, settingsRequest, result.revision, preset,
      [...args, '--revision', String(result.revision), '--preset', preset]);
    if (!available(a)) return;
    if (saved.status !== 'settings' || saved.current?.id !== preset) {
      a.ctx.ui.notify(saved.next_action || 'Selection not confirmed. Check /fleet before continuing.', 'warning');
      return;
    }
    a.ctx.ui.notify(`Saved · ${workerLabel(saved.current)}`, 'info');
    return saved;
  }

  function instruction(requests) {
    return {customType:'maven.fleet.intake', display:false,
      content:`The owner delegated only the /fleet-marked prompts, including questions. In order: ${requests.map(id => `request ${id}`).join(', ')}. Call ${intake} once per request with title and a self-contained, sanitized brief using conversation context. For a continuation supply the original assignment and brief instead. Planning and context reads may precede intake. Never perform delegated work inline, repeat uncertain work, or infer tool approval. Keep IDs private. A worker turn ending is not assignment completion; verify its report and output.`};
  }
  function originalPrompt(a, ticket) {
    // No prompt is duplicated in Fleet's database. Only the original leader
    // branch can supply the exact text for an explicitly resumed intake.
    const branch = a.ctx.sessionManager.getBranch?.() || [];
    for (let i = branch.length - 1; i >= 0; i--) {
      const m = branch[i].message;
      if (m?.role !== 'user' || m.attribution === 'agent') continue;
      const text = typeof m.content === 'string' ? m.content :
        Array.isArray(m.content) && m.content.filter(x => x.type === 'text').map(x => x.text).join('');
      if (!text) continue;
      if (promptDigest(text) === ticket.prompt_digest) return text;
    }
  }
  async function resumeBrief(a, ticket) {
    const request = ticket.request_id;
    const queued = a.inputs.find(x => x.request === request);
    if (a.requests.has(request) || (queued && (a.ctx.isIdle?.() !== true || a.ctx.hasPendingMessages?.() !== false)))
      return a.ctx.ui.notify('This delegation is still being prepared. Wait for it to settle.', 'info');
    // If OMP dropped the queued input, there is no proven branch message
    // for this gesture. Offer cancellation, not replay of an older copy.
    const original = !queued && originalPrompt(a, ticket);
    const resume = 'Resume preparing the brief';
    const cancel = 'Cancel delegation';
    const settings = await invoke(a.instance, ['settings', ...a.args]);
    const ready = original && settings.version === ticket.configured;
    const title = ready ? 'Interrupted delegation' : original ?
      'Worker settings changed. Cancel before delegating again.' : 'Original prompt unavailable on this branch.';
    const choice = await select(a, title, ready ? [resume, cancel] : [cancel]);
    if (choice === cancel) {
      const result = await decide(a, request, ticket.revision, null,
        ['cancel', ...a.args, '--request', request, '--revision', String(ticket.revision)]);
      if (result.state === 'cancelled' && queued) a.inputs = a.inputs.filter(x => x !== queued);
      if (live(a)) announce(a, result);
    } else if (choice === resume && ready) {
      const current = await invoke(a.instance, ['queue', ...a.args, '--request', request]);
      if (!available(a) || current.state !== 'awaiting_brief' || current.revision !== ticket.revision) return;
      a.requests.set(request, {version:ticket.configured, state:'pending'});
      a.batch.add(request);
      a.fleetTurn = true;
      const message = instruction([request]);
      message.content += `\nResume only this previously marked request. Use its original context, not later unmarked work:\n${original}`;
      try {
        await pi.sendMessage(message, {deliverAs:'followUp', triggerTurn:true});
      } catch {
        if (a.requests.get(request)?.state === 'pending') {
          a.requests.delete(request);
          a.batch.delete(request);
        }
        if (live(a)) a.ctx.ui.notify('Resume not confirmed. Check /fleet-pending and the original assignment.', 'warning');
      }
    }
  }

  // One-off recovery for previously deferred briefs. Never replay them as new owner inputs.
  pi.registerCommand('fleet-pending', {description:'Resume or cancel a deferred assignment by name',
    async handler(_args,ctx) {
      if (!current(ctx) || active.role !== 'leader') return;
      const a = active;
      await serialized(a, async () => {
        const queue = await invoke(a.instance, ['queue', ...a.args]);
        if (!available(a)) return;
        const waiting = queue.items?.filter(x => offer(x,x.request_id) || x.state === 'awaiting_brief');
        if (!waiting?.length) return ctx.ui.notify(queue.next_action || 'No deferred assignments.', 'info');
        const names = waiting.map((x,i) => `${i+1}. ${x.title || `Interrupted delegation · ${new Date(x.created*1000).toLocaleString()}`}`);
        const index = waiting.length === 1 ? 0 : names.indexOf(await select(a,'Deferred assignments',names));
        if (index < 0) return;
        if (waiting[index].state === 'awaiting_brief') return resumeBrief(a, waiting[index]);
        const request = waiting[index].request_id;
        const harnesses = new Set(waiting[index].options.filter(x => x.refresh).map(x => x.harness));
        for (const harness of harnesses) {
          if (!available(a)) return;
          await invoke(a.instance, ['settings', ...a.args, '--harness', harness]);
        }
        const item = await invoke(a.instance, ['queue', ...a.args, '--request', request]);
        if (!available(a) || !offer(item,request)) return;
        const routes = item.options.filter(x => x.eligible);
        const labels = routes.map((x,i) => `${i+1}. ${workerLabel(x)} · ${x.account}`);
        const disabled = item.options.filter(x => !x.eligible);
        labels.push('Cancel assignment', ...disabled.map(x => `Unavailable · ${x.label} — ${x.reason}`));
        const answer = await select(a, item.title, labels);
        if (!answer) return;
        const selection = labels.indexOf(answer);
        if (selection > routes.length) return ctx.ui.notify(answer, 'info');
        const preset = routes[selection]?.id ?? null;
        const result = await decide(a, request, item.revision, preset,
          [preset ? 'select' : 'cancel', ...a.args, '--request', request, '--revision', String(item.revision),
           ...(preset ? ['--preset',preset] : [])]);
        await outcome(a, request, result, true);
      });
    }});

  async function prepare(ctx, parsed) {
    if (ctx.mode !== 'tui' || ctx.hasUI === false || ctx.agent.kind !== 'main') return;
    if (!current(ctx)) await enter(null,ctx);
    if (!current(ctx) || active.role !== 'leader') {
      ctx.ui.notify('Use /fleet in a registered OMP leader.', 'warning');
      return;
    }
    const a = active;
    if (a.approvals.size || ctx.sessionModes?.getState().plan === 'active') {
      ctx.ui.notify('Finish the open approval or leave plan mode before using /fleet.', 'warning');
      return;
    }
    return serialized(a, async () => {
      let saved = await invoke(a.instance, ['settings', ...a.args]);
      if (!available(a)) return;
      if (saved.status !== 'settings') {
        ctx.ui.notify('Could not read worker settings. Check the registered leader.', 'warning');
        return;
      }
      if (parsed.configure || !saved.current) saved = await configure(a, saved.current);
      if (!saved?.current || !parsed.prompt || !available(a)) return;
      // Keep the explicit marker through the input pipeline. A cancelled or
      // queued turn can never confer delegation on identical unmarked text.
      return {text:`${parsed.prompt} /fleet`, version:saved.version};
    });
  }
  // OMP times out an input hook after 30 seconds and then runs the original
  // input. Consume it synchronously; the human dialog has no such deadline.
  function enqueue(ctx, parsed, images) {
    const session = ctx.sessionManager.getSessionId();
    ctx.setTimeout(async () => {
      if (ctx.sessionManager.getSessionId() !== session) return;
      const input = await prepare(ctx, parsed);
      if (!input || !current(ctx) || active.session !== session) return;
      const a = active;
      const request = input.request = randomUUID();
      // Reserve the gesture before OMP can interrupt or coalesce delivery.
      // Only the digest crosses this boundary; a ticket cannot start a worker.
      a.requests.set(request, {state:'staging'});
      const staged = await invoke(a.instance, ['intake', ...a.args, '--request', request,
        '--configured', String(input.version), '--prompt-digest', promptDigest(input.text)]);
      a.requests.delete(request);
      if (!live(a)) return;
      if (staged.state !== 'awaiting_brief' || staged.request_id !== request)
        return ctx.ui.notify('No new delegation confirmed. Check /fleet-pending before trying again.', 'warning');
      a.inputs.push(input);
      try {
        await pi.sendUserMessage(images?.length ? [{type:'text',text:input.text},...images] : input.text,
          {deliverAs:'followUp'});
      } catch {
        const index = a.inputs.indexOf(input);
        if (index >= 0) a.inputs.splice(index,1);
        if (live(a)) ctx.ui.notify('Prompt delivery interrupted. Check /fleet-pending before trying again.', 'warning');
      }
    }, 0);
  }
  pi.registerCommand('fleet', {description:'Configure workers, or /fleet <prompt> to use the saved worker',
    handler(args,ctx) { enqueue(ctx, marker(`/fleet ${args}`)); }});
  pi.on('input', (event,ctx) => {
    if (event.source !== 'interactive' || ctx.agent.kind !== 'main' || active?.role === 'worker') return;
    const parsed = marker(event.text);
    if (!parsed) return;
    enqueue(ctx, parsed, event.images);
    return {handled:true};
  });
  pi.on('before_agent_start', (event,ctx) => {
    if (!current(ctx) || active.role !== 'leader') return;
    const a = active;
    if (event.reason === 'revive') return;
    a.fleetTurn = agentNotice.test(event.prompt);
    a.reminded = undefined;
    if (a.batch.size && a.prepared === event.prompt && !a.inputs.length) {
      // OMP may repeat policy preparation for the same delivery.
      const pending = [...a.batch].filter(id => a.requests.get(id)?.state === 'pending');
      if (pending.length) return {message:instruction(pending)};
    }
    a.batch.clear();
    a.prepared = undefined;
    if (!a.inputs.length) return;
    // OMP joins queued user prompts with a blank line. Only the marked
    // messages in this batch belong to workers, never adjacent local work.
    let batch = `\n\n${event.prompt.trim()}\n\n`;
    const requests = [];
    a.inputs = a.inputs.filter(input => {
      const part = `\n\n${input.text}\n\n`;
      const index = batch.indexOf(part);
      if (index < 0) return true;
      batch = batch.slice(0,index) + '\n\n' + batch.slice(index + part.length);
      const request = input.request;
      a.requests.set(request, {version:input.version, state:'pending'});
      a.batch.add(request);
      requests.push(request);
      return false;
    });
    if (!requests.length) return;
    a.prepared = event.prompt;
    a.fleetTurn = true;
    return {message:instruction(requests)};
  });
  const z = pi.zod;
  pi.registerTool({name:intake, label:'Start worker', deferrable:false,
    description:'Only for a current explicit /fleet request. Supply a title and sanitized brief, or the original assignment and follow-up brief.',
    parameters:z.object({request:z.string(), title:z.string().optional(), brief:z.string(), assignment:z.string().optional(), scope:z.string().optional()}),
    async execute(_id, {request,title,brief,assignment,scope}, _signal, _progress, ctx) {
      const a = active, turn = a?.requests.get(request);
      if (_signal?.aborted || !current(ctx) || a.role !== 'leader' || turn?.state !== 'pending')
        return receipt({status:'unchanged', next_action:'No new worker started by this call. Inspect the original assignment or use /fleet-pending for interrupted requests.'});
      if (!brief?.trim() || (!title?.trim() && !assignment))
        return receipt({status:'blocked', next_action:'Supply a brief and a title or follow-up assignment.'});
      turn.state = 'routing';
      try {
        if (assignment) {
          const item = await invoke(a.instance, ['intake',...a.args,'--request',request,'--assignment',assignment]);
          if (_signal?.aborted || !live(a) || item.assignment_id !== assignment || item.state !== 'ready' || !item.directory)
            return receipt({status:'hold',next_action:'Check the original worker before sending. Do not respawn.'});
          return receipt(await invoke(a.instance, ['followup','--directory',item.directory,'--machine',item.machine,
            '--session',item.session_id,'--request',request],brief));
        }
        const result = await invoke(a.instance, ['dispatch', ...a.args,'--origin','owner','--request',request,
          '--configured',String(turn.version)], JSON.stringify({title,brief,scope}));
        return receipt(await outcome(a, request, result, false));
      } finally {
        a.requests.delete(request);
        a.batch.delete(request);
        if (!a.batch.size) a.prepared = undefined;
      }
    }});

  pi.on('tool_call', async (event,ctx) => {
    if (!current(ctx)) return;
    const {toolName,input} = event;
    if (toolName === 'bash' && /\bmaven-fleet\s+(?:select|cancel|revise|settings)\b/.test(input?.command))
      return {block:true,reason:'Only the native Fleet workflow can submit owner choices or changes.'};
    if (toolName === 'peer_send') {
      const id = /^\[agent via Collective: request=([0-9a-f-]{36})\b/.exec(input.message)?.[1];
      if (id) {
        const result = await invoke(active.instance, ['peer-check','--request',id],JSON.stringify({to:input.to,message:input.message}));
        if (!current(ctx) || result.status !== 'verified') return {block:true,reason:'Fleet target or delivery changed. Inspect the original request; do not resend.'};
      }
    }
    if (!active.batch.size || toolName === intake) return;
    // Allow planning and local context gathering before a sanitized brief.
    // A later, unmarked batch is not another delegation.
    if (['todo','read','glob','grep','lsp','maven_context','mcp__maven_context','maven_local_read',
         'mcp__maven_local_read','maven_orient','mcp__maven_orient'].includes(toolName)) return;
    if (toolName === 'bash' && /^\s*(?:maven_fleet_intake|(?:mcp__)?maven_(?:context|orient|local_read))(?:\s|$)/.test(input?.command)) return;
    return {block:true,reason:intakeReminder};
  });
  pi.on('tool_approval_requested', (event,ctx) => {
    if (current(ctx)) active.approvals.add(event.approvalId);
  });
  pi.on('tool_approval_resolved', (event,ctx) => {
    if (current(ctx)) active.approvals.delete(event.approvalId);
  });
  pi.on('tool_result', async (event,ctx) => {
    if (!current(ctx) || active.role !== 'leader' || !active.fleetTurn) return;
    // Both native MCP and omp's command bridge return through this hook.
    const {toolName,input} = event;
    if (![intake,'maven_local_write','mcp__maven_local_write'].includes(toolName) &&
        !(toolName === 'bash' && /\b(?:maven_fleet_intake|(?:mcp__)?maven_local_write|maven-fleet\s+(?:exit|close|supervise))\b/.test(input?.command))) return;
    const a = active;
    const note = await supervise(a);
    if (note && note !== a.reminded) {
      a.reminded = note;
      return {additionalContext:note};
    }
  });
  pi.on('agent_end', (event,ctx) => {
    if (!current(ctx) || !active.requests.size) return;
    // A stopped loop cannot confer authority on the next local prompt.
    // Retire only the in-memory proof, not the durable unsubmitted ticket.
    let interrupted = false;
    for (const [id,turn] of active.requests) {
      if (turn.state !== 'pending') continue;
      active.requests.delete(id);
      active.batch.delete(id);
      interrupted = true;
    }
    if (interrupted) {
      active.prepared = undefined;
      ctx.ui.notify('Delegation paused before submission. Resume or cancel with /fleet-pending.', 'info');
    }
  });
  pi.on('session_stop', async (_event,ctx) => {
    if (!current(ctx) || active.role !== 'leader') return;
    const a = active;
    if (a.batch.size) {
      if (a.reminded === intakeReminder) return;
      a.reminded = intakeReminder;
      return {continue:true, additionalContext:intakeReminder};
    }
    if (!a.fleetTurn) return;
    // Catch writes outside tool_result and interrupted/restarted turns. Never
    // trap a leader in a stop loop waiting for another person or a held worker.
    const note = await supervise(a);
    if (note && note !== a.reminded) {
      a.reminded = note;
      return {continue:true, additionalContext:note};
    }
  });
}
