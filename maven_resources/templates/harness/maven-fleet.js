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
const modes = new Map([
  ['off', 'Off · Handle new turns here'],
  ['auto', 'Auto · Delegate tasks, answer questions here'],
  ['ask', 'Ask · Choose leader or worker on each new turn'],
  ['always', 'Always · Delegate new tasks and questions'],
]);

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
  return {content:[{type:'text', text:JSON.stringify(doc)}], details:doc};
}

function handback(items) {
  const lines = items.map(x => {
    const target = `${x.assignment_id} session ${x.session_id} ${x.terminal} directory ${JSON.stringify(x.directory)}`;
    const request = x.request_id ? ` request ${x.request_id}` : '';
    const peer = x.harness !== 'agy' && x.status === 'exit_requested' && x.peer ? ` Verified peer: ${x.peer}.` : '';
    return `${x.harness || 'omp'} ${target}: ${x.status}${request}.${peer} ${x.next_action}`;
  });
  if (items.some(x => x.harness !== 'agy'))
    lines.push('omp only: for exit_requested, check the original worker route and if not already relayed, give that worker the exact request ID via peer_send and ask it to confirm ready-to-exit --nothing-pending. Only after fresh readiness and checking holds, focus and dialogs, supervise the single typed /exit with the exit helper. Automatic cleanup is limited to the exact stopped omp session via the SDK after independent close review.');
  if (items.some(x => x.harness === 'agy'))
    lines.push('agy only: when allowed, ask the owner to relay the exact outstanding exit request directly in the verified original agy terminal and obtain worker confirmation. After fresh readiness, no holds and no dialog, only the owner may supervise a manual /exit in that terminal. Do not use omp commands. Require independent native readback before confirming agy cleanup.');
  return `MAVEN Fleet: task completion is not worker closure. Handle these outstanding handbacks one at a time before declaring completion, or report the exact blocker:
${lines.join('\n')}
Never repeat an uncertain send or replace a request. Wait for worker confirmation and check maven-fleet exit --status before exit; verify finished, then independently review close. Never automate keys or pickers. Stop on pending work, holds or uncertainty.`;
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
      profile, cwd:a.ctx.cwd, role:a.role, requests:[], choices:a.choices};
    // Do not expose a dispatchable owner ID while the owner is deciding.
    for (const [id,turn] of a.requests)
      if (turn.mode !== 'ask' || turn.state === 'routing') doc.requests.push(id);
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
      if (!Array.isArray(result.items)) {
        if (!a.held) a.ctx.ui.notify('MAVEN Fleet: recovery held. Inspect queue before dispatching again.', 'warning');
        a.held = true;
        return schedule(a, 15000);
      }
      a.held = false;
      if (Array.isArray(result.closeouts)) {
        const notice = result.closeouts.length ? handback(result.closeouts) : undefined;
        if (notice && notice !== a.notice) a.ctx.ui.notify(notice, 'warning');
        a.notice = notice;
      }
      for (const item of result.items) {
        const state = item.state || item.status;
        if (a.states.get(item.request_id) === state) continue;
        a.states.set(item.request_id, state);
        announce(a, item);
      }
      if (result.pending) schedule(a, result.items.some(x => x.state === 'awaiting_start') ? 1000 : 15000);
      else a.states.clear();
    }, delay);
  }
  async function enter(_event, ctx) {
    if (ctx.agent.kind !== 'main' || ctx.mode !== 'tui') return;
    // Refreshing the same seat via /fleet must not drop live intake IDs or approvals.
    const refresh = _event === null && current(ctx);
    if (!refresh) leave();
    const rev = revision, session = ctx.sessionManager.getSessionId(), instance = randomUUID();
    const identity = await invoke(instance, ['identify','--cwd',ctx.cwd,'--session',session]);
    if (rev !== revision || session !== ctx.sessionManager.getSessionId()) return;
    if (refresh) {
      if (identity.status === 'enrolled' && active.role === identity.role && active.root === identity.root) {
        if (identity.delegation) active.delegation = identity.delegation;
        return schedule(active, 100);
      }
      leave();
    }
    if (identity.status !== 'enrolled') {
      if (identity.status !== 'unmanaged')
        ctx.ui.notify('MAVEN Fleet enrollment check failed. Use /fleet to refresh before delegating.', 'warning');
      return;
    }
    const a = {ctx, instance, session, root:identity.root, role:identity.role, args:['--cwd',identity.root,'--session',session],
      inputs:new Map(), requests:new Map(), states:new Map(), approvals:new Set(), stop:new AbortController(),
      choices:[], suggest:true, delegation:identity.delegation ?? {mode:'auto', revision:1}};
    active = a;
    try {
      opening ??= listen(snapshot);
      server = await opening;
    } catch {
      opening = undefined;
      if (active === a) leave();
      ctx.ui.notify('MAVEN Fleet identity unavailable. Check this omp session and restart before dispatch.', 'warning');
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
    const next = item.followup || item.stale ? item.next_action :
      state === 'awaiting_selection' ? `Choose or cancel with /fleet pick ${item.request_id}.` : item.next_action || '';
    a.ctx.ui.notify(`Fleet ${item.assignment_id || item.request_id || ''}: ${state} ${item.terminal || ''} ${next}`.trim(),
      item.followup || item.stale || ['unknown','launch_failed','blocked','hold','conflict'].includes(state) ? 'warning' : 'info');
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
      const original = result.original_request_id || request;
      const next = result.state === 'awaiting_selection' ? `Use /fleet pick ${original} for the original brief.` :
        `Inspect original request ${original} before any follow-up.`;
      result = {...result, followup:true, next_action:`Existing assignment. The additional brief was not sent or applied. ${next}`};
    } else if (result.stale) {
      result = {...result, next_action:`The offer changed. No choice applied. Re-pick with /fleet pick ${request}.`};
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
  async function pick(a, request, signal) {
    // A queued dialog may have waited through another selection or clarification.
    const item = await invoke(a.instance, ['queue', ...a.args, '--request', request]);
    if (!live(a) || signal.aborted || a.approvals.size || !offer(item, request)) return item;
    const {revision} = item;
    const available = [], excluded = [];
    for (const option of item.options) {
      if (option.eligible !== true) excluded.push(`${option.label}: ${option.reason || 'unavailable'}`);
      else if (a.suggest && option.id === item.suggest) available.unshift(option);
      else available.push(option);
    }
    if (excluded.length) a.ctx.ui.notify(`Fleet unavailable: ${excluded.join('; ')}`, 'warning');
    if (!available.length) a.ctx.ui.notify(item.next_action || 'No eligible Fleet presets. Review the catalog.', 'warning');
    const label = x => {
      const reason = x.reason || 'quota unknown';
      const detail = a.suggest ? reason : reason.replace(/^(Task keyword match|First suitable saved preference)\. /, '');
      return `${a.suggest && x.id === item.suggest ? 'Suggested: ' : ''}${x.id === item.last ? 'Last: ' : ''}${x.label} [${x.id}] — ${detail}`;
    };
    const groups = new Map();
    for (const x of available) {
      const key = x.provider ? `${x.harness} / ${x.provider}` : x.id;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(x);
    }
    const rows = new Map();
    for (const [key, group] of groups) {
      rows.set(label(group[0]), group[0]);
      if (group.length > 1) rows.set(`More · ${key} · models and effort`, group);
    }
    const cancel = 'Cancel assignment';
    const title = `Fleet · ${request.slice(0,8)} · ${item.title} · Esc to defer`;
    const selected = await a.ctx.ui.select(title, [...rows.keys(), 'Decide later', cancel], {signal});
    if (!live(a) || signal.aborted || a.approvals.size) return item;
    let choice = rows.get(selected);
    if (Array.isArray(choice)) {
      const labels = choice.map(x => `${x.model} · ${x.effort || 'fixed'} · ${label(x)}`);
      const alternative = await a.ctx.ui.select(title, labels, {signal});
      if (!live(a) || signal.aborted || a.approvals.size) return item;
      choice = choice[labels.indexOf(alternative)];
    }
    if (!choice && selected !== cancel) return item;
    const preset = selected === cancel ? null : choice.id;
    const args = [preset === null ? 'cancel' : 'select', ...a.args, '--request', request, '--revision', String(revision)];
    if (preset !== null) args.push('--preset', preset);
    return decide(a, request, revision, preset, args);
  }
  async function setMode(a, mode) {
    const {ui} = a.ctx;
    const {mode:currentMode,revision} = a.delegation;
    if (!mode) {
      const answer = await ui.select(`Fleet mode · ${currentMode} · this project on this machine`,
        [...modes.values()], {signal:a.stop.signal});
      if (!live(a) || a.approvals.size || !answer) return;
      mode = [...modes].find(([,label]) => label === answer)?.[0];
    }
    if (!mode) return;
    if (mode === currentMode) return ui.notify(`Fleet mode: ${modes.get(mode)}.`, 'info');
    const result = await decide(a, '00000000-0000-0000-0000-000000000001', revision, mode,
      ['mode', ...a.args, '--revision', String(revision), '--set', mode]);
    if (!live(a)) return;
    if (result.status !== 'delegation' || result.mode !== mode || result.revision !== revision + 1) {
      // A lost reply may follow a committed change. Refresh, never resubmit.
      await enter(null,a.ctx);
      return ui.notify(`Fleet mode change not confirmed. ${live(a) ? `Current mode: ${a.delegation.mode}.` : 'Refresh with /fleet.'}`, 'warning');
    }
    a.delegation = result;
    ui.notify(`Fleet mode: ${modes.get(mode)}. Saved for this project on this machine.`, 'info');
  }
  async function askDelegate(a, title, signal) {
    if (signal.aborted || a.approvals.size) return;
    const here = 'Handle here · leader', worker = 'Delegate · worker';
    const answer = await a.ctx.ui.select(`Fleet · ${title} · Esc to cancel`, [here, worker], {signal});
    if (!live(a) || signal.aborted || a.approvals.size) return;
    if (answer === here) return 'inline';
    if (answer === worker) return 'worker';
  }
  async function autoPolicy(a, enable) {
    const args = ['auto', ...a.args];
    const policy = await invoke(a.instance, args);
    if (!live(a) || a.approvals.size) return;
    const {ui} = a.ctx;
    if (policy.status !== 'auto_policy' || !validRevision(policy.revision) || !Array.isArray(policy.options))
      return ui.notify(policy.next_action || 'Fleet Auto policy unavailable. Inspect the local catalog.', 'warning');
    if (policy.enabled === enable)
      return ui.notify(`Fleet Auto is already ${enable ? 'on' : 'off'}.`, 'info');
    if (enable && !policy.options.length)
      return ui.notify('Fleet Auto stays off: no pre-approved presets. Review the local catalog.', 'warning');
    const action = enable ? 'enable' : 'disable';
    const review = enable ? [
      'For new work, allow Fleet to choose automatically among these pre-approved presets when eligible:',
      ...policy.options.map(x => `${x.label} [${x.id}] — ${x.eligible ? 'eligible' : `held: ${x.reason || 'unavailable'}`}`)
    ].join('\n') : 'Return to manual selection for new work. Existing choices stay unchanged.';
    const ok = await ui.confirm(`Fleet · ${enable ? 'Enable' : 'Disable'} Auto?`, review, {signal:a.stop.signal});
    if (ok !== true || !live(a) || a.approvals.size) return;
    // Reserved policy proof only. Never create an intake ID or a dispatch for it.
    let result = await decide(a, '00000000-0000-0000-0000-000000000000', policy.revision, action,
      [...args, '--revision', String(policy.revision), '--set', action]);
    if (result.status === 'unknown' && live(a)) result = await invoke(a.instance, args);
    if (!live(a)) return;
    if (result.status !== 'auto_policy' || result.enabled !== enable)
      return ui.notify(result.next_action || 'Fleet Auto change not confirmed. Inspect the current policy before trying again.', 'warning');
    ui.notify(`Fleet Auto is ${enable ? 'on' : 'off'} for new work. Existing choices are unchanged.`, 'info');
  }
  async function reopen(a, request) {
    if (!request) {
      const queue = await invoke(a.instance, ['queue', ...a.args]);
      if (!live(a) || a.approvals.size) return;
      if (!Array.isArray(queue.items)) return announce(a, queue);
      const waiting = queue.items.filter(x => offer(x, x.request_id));
      if (!waiting.length) return a.ctx.ui.notify('Fleet: no assignments awaiting selection.', 'info');
      let item = waiting[0];
      if (waiting.length > 1) {
        const labels = waiting.map(x => `${x.title} [${x.request_id}]`);
        const selected = await a.ctx.ui.select('Fleet · choose an assignment', labels, {signal:a.stop.signal});
        item = waiting[labels.indexOf(selected)];
        if (!item || !live(a)) return;
      }
      request = item.request_id;
    }
    await outcome(a, request, await pick(a, request, a.stop.signal), true);
  }
  pi.registerCommand('fleet', {description:'mode [off|auto|ask|always] · pick [request UUID] · suggest [on|off] · auto [off] for presets',
    async handler(args,ctx) {
      if (ctx.mode !== 'tui' || ctx.hasUI === false || ctx.agent.kind !== 'main') return;
      const command = args.trim();
      const pickArgs = /^pick(?:\s+([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}))?$/.exec(command);
      const suggest = /^suggest(?:\s+(on|off))?$/.exec(command);
      const auto = /^auto(?:\s+(off))?$/.exec(command);
      const mode = /^mode(?:\s+(off|auto|ask|always))?$/.exec(command);
      if (command && !pickArgs && !suggest && !auto && !mode)
        return ctx.ui.notify('Use /fleet, /fleet mode [off|auto|ask|always], /fleet pick [request UUID], /fleet suggest [on|off], or /fleet auto [off] for presets.', 'warning');
      if (!command || !current(ctx)) await enter(null,ctx);
      if (!current(ctx)) return ctx.ui.notify('No local Fleet seat. Check maven-address registration.', 'info');
      const a = active;
      if (!command || a.role !== 'leader') ctx.ui.notify(`MAVEN Fleet: ${a.role}, ${a.session}${a.role === 'leader' ? ` · mode: ${a.delegation.mode}` : ''}`, 'info');
      if (a.role !== 'leader') return;
      if (suggest) {
        a.suggest = suggest[1] ? suggest[1] === 'on' : !a.suggest;
        return ctx.ui.notify(`Fleet suggestions ${a.suggest ? 'on' : 'off'} for this session.`, 'info');
      }
      if (a.dialog || a.approvals.size) return ctx.ui.notify('Finish the open dialog before using /fleet.', 'warning');
      if (mode) return serialized(a, () => setMode(a, mode[1]));
      await serialized(a, () => auto ? autoPolicy(a, !auto[1]) : reopen(a, pickArgs?.[1]));
    }});

  // Only interactive ingress creates an ID. Delivery/steering retries reuse it. OMP does not
  // emit input on history replay, automated API messages, or synthetic continuations.
  pi.on('input', (event,ctx) => {
    if (!current(ctx) || active.role !== 'leader' || event.source !== 'interactive') return;
    const text = event.text.trim();
    if (!text || /^[\/!]/.test(text) || agentNotice.test(text) || ctx.sessionModes?.getState().plan === 'active') return;
    if (active.delegation.mode === 'off') return;
    if (active.inputs.size + active.requests.size >= 64) {
      ctx.ui.notify('Fleet intake at capacity. No dispatch for this input; inspect the queue.', 'warning');
      return;
    }
    const id = randomUUID();
    active.inputs.set(id, active.delegation.mode);
    return {text:`${text}\n\n[MAVEN Fleet request ${id}]`};
  });
  pi.on('before_agent_start', (event,ctx) => {
    if (!current(ctx) || active.role !== 'leader' || event.reason === 'revive') return;
    active.reminded = undefined;
    const ids = [];
    for (const [,id] of event.prompt.matchAll(/^\[MAVEN Fleet request ([0-9a-f-]{36})\]$/gm)) {
      const mode = active.inputs.get(id);
      if (mode) {
        active.inputs.delete(id);
        active.requests.set(id, {state:'pending',mode});
      }
      const turn = active.requests.get(id);
      if (turn?.state !== 'pending') continue;
      ids.push(`${id}: ${turn.mode}`);
    }
    if (ids.length) return {message:{customType:'maven.fleet.intake', display:false,
      content:`Route each fresh owner request (ID: mode — ${ids.join(', ')}) using ${intake} before work. Use task for new work including investigations and edits, question for new questions. Supply a sanitized title and self-contained brief for tasks and for questions in ask/always mode; no secrets, raw evidence or authorization tokens. The extension applies the mode. If inline, handle it here. If cancelled, stop. Status, approvals, coordination, planning only, explicit inline requests and database reconcile stay inline in every mode. Send continuations to the existing worker, never create another on uncertainty. A blocked or queued assignment stays with Fleet. Never assume completion from dispatch.`}};
  });
  const z = pi.zod;
  pi.registerTool({name:intake, label:'Route owner request', deferrable:false,
    description:'Required once per fresh MAVEN Fleet request. Supply title and brief for task and for question in ask/always mode. Continuation: followup with assignment UUID and brief. Leader only: coordination, approval, inline, clarify.',
    parameters:z.object({request:z.string(), kind:z.enum(['task','followup','question','coordination','approval','inline','clarify']),
      title:z.string().optional(), brief:z.string().optional(), assignment:z.string().optional(), scope:z.string().optional()}),
    async execute(_id, params, signal, _progress, ctx) {
      const a = active, {request,kind,title,brief,assignment,scope} = params;
      const turn = a?.requests.get(request);
      if (!current(ctx) || a.role !== 'leader' || turn?.state !== 'pending')
        return receipt({status:'blocked', next_action:'Not a fresh owner request. Inspect the original assignment.'});
      const fresh = kind === 'task' || (kind === 'question' && (turn.mode === 'ask' || turn.mode === 'always'));
      if (!fresh && kind !== 'followup') {
        a.requests.delete(request);
        return receipt({status:'inline',kind});
      }
      if (!brief?.trim() || (fresh ? !title?.trim() : !assignment))
        return receipt({status:'blocked',next_action:'Supply a sanitized brief and a title or followup assignment.'});
      if (fresh && turn.mode === 'ask') {
        turn.state = 'deciding';
        const stop = signal ? AbortSignal.any([signal, a.stop.signal]) : a.stop.signal;
        try {
          const answer = await serialized(a, () => askDelegate(a, title, stop));
          if (!live(a) || stop.aborted || a.approvals.size || !answer)
            return receipt({status:'cancelled',next_action:'No delegation decision. Stop without starting work.'});
          if (answer === 'inline') return receipt({status:'inline',kind});
          turn.state = 'routing';
        } finally {
          // An interrupted native dialog must not strand the session behind the intake gate.
          if (turn.state === 'deciding') a.requests.delete(request);
        }
      } else turn.state = 'routing';
      let result, target;
      if (fresh) {
        target = request;
        result = await invoke(a.instance, ['dispatch',...a.args,'--request',request,'--origin','owner'],
          JSON.stringify({title,brief,assignment,scope}));
      } else {
        const item = await invoke(a.instance, ['queue',...a.args,'--assignment',assignment]);
        if (live(a) && item.assignment_id === assignment && item.state === 'awaiting_selection') {
          target = item.request_id;
          result = await invoke(a.instance, ['revise',...a.args,'--assignment',assignment,'--request',request], JSON.stringify({brief}));
        } else if (live(a) && item.status === 'ready' && item.assignment_id === assignment && item.directory && item.machine && item.session_id)
          result = await invoke(a.instance, ['followup','--directory',item.directory,'--machine',item.machine,'--session',item.session_id,'--request',request],brief);
        else result = {status:'hold',next_action:'Verify the existing assignment and worker before sending. Do not respawn.'};
      }
      // The intake gate covers classification and routing, never owner deliberation.
      a.requests.delete(request);
      if (!target) return receipt(result);
      const prompt = offer(result, target) && !result.followup;
      if (prompt) {
        const stop = signal ? AbortSignal.any([signal, a.stop.signal]) : a.stop.signal;
        result = await serialized(a, () => pick(a, target, stop)) ?? result;
      }
      return receipt(await outcome(a, target, result, prompt || !!result.original_request_id || !!result.followup));
    }});

  pi.on('tool_call', async (event,ctx) => {
    if (!current(ctx)) return;
    const {toolName,input} = event;
    if (toolName === 'bash' && /\bmaven-fleet\s+(?:select|cancel|revise|auto|mode)\b/.test(input?.command))
      return {block:true,reason:'Only the native Fleet workflow can submit owner choices or changes.'};
    if (toolName === 'peer_send') {
      const id = /^\[agent via Collective: request=([0-9a-f-]{36})\b/.exec(input.message)?.[1];
      if (id) {
        const result = await invoke(active.instance, ['peer-check','--request',id],JSON.stringify({to:input.to,message:input.message}));
        if (!current(ctx) || result.status !== 'verified') return {block:true,reason:'Fleet target or delivery changed. Inspect the original request; do not resend.'};
      }
    }
    if (!active.requests.size || toolName === intake) return;
    // Extension tools may also be exposed as omp bash commands. Let that command
    // reach the inner native handler; do not gate independent subagent sessions.
    if (toolName === 'bash' && /^\s*maven_fleet_intake(?:\s|$)/.test(input.command)) return;
    return {block:true,reason:`First use ${intake} to classify the submitted owner request(s): ${[...active.requests.keys()].join(', ')}.`};
  });
  pi.on('tool_approval_requested', (event,ctx) => {
    if (current(ctx)) active.approvals.add(event.approvalId);
  });
  pi.on('tool_approval_resolved', (event,ctx) => {
    if (current(ctx)) active.approvals.delete(event.approvalId);
  });
  pi.on('tool_result', async (event,ctx) => {
    if (!current(ctx) || active.role !== 'leader') return;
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
    const last = event.messages.findLast(m => m.role === 'assistant');
    if (last?.stopReason !== 'aborted' && last?.stopReason !== 'error') return;
    // An interrupted question must not strand later turns behind its intake gate.
    // In-flight dispatches retain their IDs until their original outcome returns.
    for (const [id,turn] of active.requests)
      if (turn.state === 'pending') active.requests.delete(id);
  });
  pi.on('session_stop', async (_event,ctx) => {
    if (!current(ctx) || active.role !== 'leader') return;
    const a = active;
    if (a.requests.size) return {decision:'block',reason:`Missing ${intake} decision for ${[...a.requests.keys()].join(', ')}.`};
    // Catch writes outside tool_result and interrupted/restarted turns. Never
    // trap a leader in a stop loop waiting for another person or a held worker.
    const note = await supervise(a);
    if (note && note !== a.reminded) {
      a.reminded = note;
      return {continue:true, additionalContext:note};
    }
  });
}
