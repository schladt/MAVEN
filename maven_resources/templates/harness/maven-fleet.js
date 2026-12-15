// Installed by the reviewed MAVEN harness transaction. No cloud access or session enrollment.
import { createHash, randomUUID } from 'node:crypto';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';

const BIN = __MAVEN_FLEET_BIN__;
const terminal = process.env.HC_TERMINAL_ID;
const profile = process.env.OMP_PROFILE || process.env.PI_PROFILE || 'default';
const home = BIN.endsWith('/venv/bin/maven-fleet') ? path.resolve(path.dirname(BIN), '../..') : process.env.MAVEN_HOME;
const agentNotice = /^\s*(?:<hc\b|\[collective\]|\[agent via (?:herdr|collective)\b|<irc\b|\[MAVEN[- ](?:Team|Fleet)\b)/i;
const intake = 'maven_fleet_intake';

// No shell interpolation. A timeout is an unknown outcome, never permission to replay.
function invoke(instance, args, input = '') {
  return new Promise(resolve => {
    const proc = spawn(BIN, args, {env: {...process.env, MAVEN_HOME: home,
      PATH: [path.dirname(BIN), path.join(os.homedir(), '.local/bin'), process.env.PATH].filter(Boolean).join(':'),
      MAVEN_FLEET_PID: String(process.pid), MAVEN_FLEET_INSTANCE: instance},
      stdio: ['pipe', 'pipe', 'ignore'], timeout: 30000});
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
    const peer = x.status === 'exit_requested' && x.peer ? ` Verified peer: ${x.peer}.` : '';
    return `${target}: ${x.status}${request}.${peer} ${x.next_action}`;
  });
  return `MAVEN Fleet: task completion is not worker closure. Handle these outstanding handbacks one at a time before declaring completion, or report the exact blocker:
${lines.join('\n')}
Only for exit_requested, check the original worker route and if not already relayed, give that worker the exact request ID via peer_send and ask it to confirm ready-to-exit --nothing-pending. Never repeat an uncertain send or replace a request. Wait for worker confirmation and check maven-fleet exit --status on that directory. Only after fresh readiness and checking holds, focus and dialogs, supervise the single typed /exit with the exit helper; verify finished, then independently review close. No automatic keys or deletion. Stop on pending work, holds or uncertainty.`;
}

export default function fleet(pi) {
  if (!/^t[0-9a-z]+$/.test(terminal || '')) return;
  let active, server, opening, revision = 0;
  const current = ctx => active && ctx.agent.kind === 'main' && ctx.sessionManager.getSessionId() === active.session;
  const snapshot = () => {
    const a = active;
    if (!a || !current(a.ctx)) return null;
    const file = a.ctx.sessionManager.getSessionFile?.();
    if (!file) return null;
    return {pid:process.pid, instance:a.instance, session_id:a.session, session_file:file, terminal,
      profile, cwd:a.ctx.cwd, role:a.role, requests:[...a.requests.keys()]};
  };
  function leave() {
    revision++;
    if (active?.timer) active.ctx.clearTimer(active.timer);
    active = undefined;
  }
  // A completed task is durable; neither a classified approval nor a tool's
  // input proves it. Always have the CLI read back the current bound record.
  function deferred(a) {
    return a.requests.size || a.approvals.size || a.ctx.hasPendingMessages?.();
  }
  async function supervise(a) {
    if (deferred(a)) return;
    const result = await invoke(a.instance, ['supervise', ...a.args]);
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
      const result = await invoke(a.instance, ['recover', ...a.args, ...(launchesOnly ? ['--launch-only'] : [])]);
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
        a.ctx.ui.notify(`Fleet ${item.assignment_id}: ${state} ${item.terminal || ''} ${item.next_action || ''}`.trim(),
          ['unknown','launch_failed','blocked'].includes(state) ? 'warning' : 'info');
      }
      if (result.pending) schedule(a, result.items.some(x => x.state === 'awaiting_start') ? 1000 : 15000);
      else a.states.clear();
    }, delay);
  }
  async function enter(_event, ctx) {
    if (ctx.agent.kind !== 'main' || ctx.mode !== 'tui') return;
    leave();
    const rev = revision, session = ctx.sessionManager.getSessionId(), instance = randomUUID();
    const identity = await invoke(instance, ['identify','--cwd',ctx.cwd,'--session',session]);
    if (rev !== revision || session !== ctx.sessionManager.getSessionId()) return;
    if (identity.status !== 'enrolled') {
      if (identity.status !== 'unmanaged')
        ctx.ui.notify('MAVEN Fleet enrollment check failed. Use /fleet to refresh before delegating.', 'warning');
      return;
    }
    const a = {ctx, instance, session, role:identity.role, args:['--cwd',identity.root,'--session',session],
      inputs:new Map(), requests:new Map(), states:new Map(), approvals:new Set()};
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
  pi.registerCommand('fleet', {description:'Refresh local MAVEN Fleet enrollment and recover pending assignments',
    async handler(_args,ctx) {
      await enter(null,ctx);
      ctx.ui.notify(current(ctx) ? `MAVEN Fleet: ${active.role}, ${active.session}` : 'No local Fleet seat. Check maven-address registration.', 'info');
    }});

  // Only interactive ingress creates an ID. Delivery/steering retries reuse it. OMP does not
  // emit input on history replay, automated API messages, or synthetic continuations.
  pi.on('input', (event,ctx) => {
    if (!current(ctx) || active.role !== 'leader' || event.source !== 'interactive') return;
    const text = event.text.trim();
    if (!text || /^[\/!]/.test(text) || agentNotice.test(text) || ctx.sessionModes?.getState().plan === 'active') return;
    if (active.inputs.size + active.requests.size >= 64) {
      ctx.ui.notify('Fleet intake at capacity. No dispatch for this input; inspect the queue.', 'warning');
      return;
    }
    const id = randomUUID();
    active.inputs.set(id, true);
    return {text:`${text}\n\n[MAVEN Fleet request ${id}]`};
  });
  pi.on('before_agent_start', (event,ctx) => {
    if (!current(ctx) || active.role !== 'leader' || event.reason === 'revive') return;
    active.reminded = undefined;
    const ids = [];
    for (const [,id] of event.prompt.matchAll(/^\[MAVEN Fleet request ([0-9a-f-]{36})\]$/gm)) {
      if (active.inputs.delete(id)) active.requests.set(id, 'pending');
      if (active.requests.get(id) !== 'pending') continue;
      ids.push(id);
    }
    if (ids.length) return {message:{customType:'maven.fleet.intake', display:false,
      content:`Route each fresh owner request (${ids.join(', ')}) using ${intake} before doing work. Default new actionable assignments to task, including investigations and edits. Provide a sanitized title and self-contained brief without secrets, raw evidence or authorization tokens. Keep questions, status, approvals, coordination, planning only, explicit inline work and database reconcile inline. Send continuations to the existing worker, never create another on uncertainty. A blocked or queued assignment stays with Fleet. Never assume completion from dispatch.`}};
  });
  const z = pi.zod;
  pi.registerTool({name:intake, label:'Route owner request', deferrable:false,
    description:'Required once per fresh MAVEN Fleet request. New work: task; continuation: followup with assignment UUID and brief. Inline exceptions: question, coordination, approval, inline, clarify.',
    parameters:z.object({request:z.string(), kind:z.enum(['task','followup','question','coordination','approval','inline','clarify']),
      title:z.string().optional(), brief:z.string().optional(), assignment:z.string().optional(), scope:z.string().optional()}),
    async execute(_id, params, _signal, _progress, ctx) {
      const a = active, {request,kind,title,brief,assignment,scope} = params;
      if (!current(ctx) || a.role !== 'leader' || a.requests.get(request) !== 'pending')
        return receipt({status:'blocked', next_action:'Not a fresh owner request. Inspect the original assignment.'});
      if (kind !== 'task' && kind !== 'followup') {
        a.requests.delete(request);
        return receipt({status:'inline',kind});
      }
      if (!brief?.trim() || (kind === 'task' ? !title?.trim() : !assignment))
        return receipt({status:'blocked',next_action:'Supply a sanitized brief and a title or followup assignment.'});
      a.requests.set(request, 'routing');
      let result;
      if (kind === 'task') {
        result = await invoke(a.instance, ['dispatch',...a.args,'--request',request,'--origin','owner'],
          JSON.stringify({title,brief,assignment,scope}));
        if (result.pending || result.state === 'awaiting_start') {
          if (a.timer) a.ctx.clearTimer(a.timer);
          a.timer = undefined;
          schedule(a, 500);
        }
      } else {
        const item = await invoke(a.instance, ['queue',...a.args,'--assignment',assignment]);
        if (current(ctx) && active === a && item.status === 'ready' && item.assignment_id === assignment && item.directory && item.machine && item.session_id)
          result = await invoke(a.instance, ['followup','--directory',item.directory,'--machine',item.machine,'--session',item.session_id,'--request',request],brief);
        else result = {status:'hold',next_action:'Verify the existing assignment and worker before sending. Do not respawn.'};
      }
      a.requests.delete(request);
      return receipt(result);
    }});

  pi.on('tool_call', async (event,ctx) => {
    if (!current(ctx)) return;
    const {toolName,input} = event;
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
    for (const [id,state] of active.requests)
      if (state === 'pending') active.requests.delete(id);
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
