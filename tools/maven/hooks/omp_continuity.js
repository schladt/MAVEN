// MAVEN OMP native continuity extension (template). Discussions arrive through the Fleet extension.
// Rendered with an explicit executable, runtime root, target kind ('project' | 'workspace' | 'nexus'),
// and canonical project UUID (when target_kind === 'project').
// Calls `maven --root PATH call OP` (which routes through tools.maven.service.request).
// Never uses shell interpolation, whitespace splitting, env command override, or basename inference.
// In 'workspace' mode, resolves project scope dynamically from verified local (device_id, path, inode)
// workspace.list bindings without globally pinning a single project UUID.
// Never caches rendered context bodies across turns; holds proof markers/digests only.
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const BIN = __MAVEN_BIN__;
const ROOT = __MAVEN_ROOT__;
const BOUND_PROJECT_ID = __MAVEN_PROJECT_ID__;
const TARGET_KIND = __MAVEN_TARGET_KIND__;
const SOFTWARE = __MAVEN_HOOK_SOFTWARE__;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

const PERMITTED_OPS = new Set([
  'system.status',
  'workspace.list',
  'turn.capture',
  'memory.restore',
  'memory.recall',
  'memory.status',
]);

function resolveExplicitProjectId() {
  if (TARGET_KIND === 'nexus') return null;
  const envId = typeof process.env.MAVEN_PROJECT_ID === 'string' ? process.env.MAVEN_PROJECT_ID.trim() : '';
  const boundId = typeof BOUND_PROJECT_ID === 'string' ? BOUND_PROJECT_ID.trim() : '';
  if (boundId && envId && boundId !== envId) return null;
  const candidate = boundId || envId;
  return UUID_RE.test(candidate) ? candidate : null;
}

function hasValidBinding() {
  if (typeof BIN !== 'string' || !BIN.length || typeof ROOT !== 'string' || !ROOT.length) return false;
  if (TARGET_KIND === 'nexus') return BOUND_PROJECT_ID === null;
  if (TARGET_KIND === 'workspace') return BOUND_PROJECT_ID === null;
  if (TARGET_KIND === 'project') return resolveExplicitProjectId() !== null;
  return false;
}

// Passes --root and ROOT as separate argv elements; no shell, no whitespace splitting, no env command override.
function runOp(op, args, timeoutMs = 15000) {
  return new Promise(resolve => {
    if (!PERMITTED_OPS.has(op) || !hasValidBinding()) {
      return resolve({ ok: false, error: 'continuity_binding_invalid' });
    }
    const proc = spawn(BIN, ['--root', ROOT, 'call', op], {
      env: process.env,
      stdio: ['pipe', 'pipe', 'ignore'],
      timeout: timeoutMs,
    });
    let stdout = '';
    proc.on('error', () => resolve({ ok: false, error: 'runner_spawn_failed' }));
    proc.stdin.on('error', () => resolve({ ok: false, error: 'runner_stdin_failed' }));
    proc.stdout.setEncoding('utf8');
    proc.stdout.on('data', chunk => {
      if (stdout.length <= 2 * 1024 * 1024) stdout += chunk;
    });
    proc.on('close', code => {
      if (code !== 0) return resolve({ ok: false, error: `runner_exit_${code}` });
      try {
        resolve({ ok: true, data: JSON.parse(stdout) });
      } catch {
        resolve({ ok: false, error: 'runner_invalid_json' });
      }
    });
    proc.stdin.end(JSON.stringify(args || {}));
  });
}

function estimateTokens(text) {
  if (!text) return 0;
  // Local estimates only; never send the system prompt or tool schemas to the service.
  return Math.ceil(Buffer.byteLength(text, 'utf8') / 3);
}

async function getContextStats(ctx, pi, event) {
  const valid = value => Number.isSafeInteger(value) && value >= 0;
  let breakdown;
  let usage;
  try {
    // Includes the native prompt, enabled tool schemas, instructions, skills and messages.
    breakdown = await ctx.getContextBreakdown?.();
  } catch {
    // Some hosts expose the method before session metrics are ready.
  }
  if (!valid(breakdown?.usedTokens)) {
    try {
      usage = ctx.getContextUsage?.() ?? ctx.sessionManager?.getContextUsage?.();
    } catch {
      // Keep the active model window and use the unknown-occupancy policy.
    }
  }

  const model = ctx.model ?? ctx.models?.current?.();
  // maxTokens is an output limit, not a context window.
  const windowSize = [breakdown?.contextWindow, usage?.contextWindow, model?.contextWindow]
    .find(value => valid(value) && value > 0) ?? 8192;
  const tokens = [breakdown?.usedTokens, usage?.tokens, usage?.usedTokens].find(valid);
  const percent = usage?.percent ?? usage?.utilizationPct;
  const stats = { model_window: windowSize };
  if (tokens !== undefined) {
    stats.current_tokens = tokens;
    stats.current_utilization_pct = 100 * tokens / windowSize;
  } else if (Number.isFinite(percent) && percent >= 0 && percent <= 100) {
    stats.current_utilization_pct = percent;
  }
  if (!event) return stats;

  // before_agent_start runs before these messages are appended. Allow for native message framing too.
  stats.pending_tokens = estimateTokens(event.prompt) + 32;
  if (valid(breakdown?.thresholdTokens) && breakdown.thresholdTokens > 0) {
    stats.harness_limit_tokens = breakdown.thresholdTokens;
  }
  if (valid(breakdown?.usedTokens) && valid(breakdown.freeTokens)) {
    stats.harness_limit_tokens = Math.min(stats.harness_limit_tokens ?? windowSize,
      breakdown.usedTokens + breakdown.freeTokens);
  }
  if (!breakdown?.usedTokens) {
    // Older hosts may only report message usage (or nothing). This is a floor,
    // not an additional charge on top of an already inclusive token reading.
    const system = event.systemPrompt ?? ctx.getSystemPrompt?.();
    let floor = estimateTokens(Array.isArray(system) ? system.join('\n') : system);
    const active = new Set(pi.getActiveTools?.());
    if (active.size) {
      for (const { name, description, parameters } of pi.getAllTools?.() ?? []) {
        if (active.has(name)) floor += estimateTokens(JSON.stringify({ name, description, parameters }));
      }
    }
    stats.native_floor_tokens = floor;
  }
  return stats;
}

// Resolve the closest enrolled directory. Detached or replaced roots cannot inherit a parent.
// Never infers from basenames or picks a default project.
async function resolveWorkspaceProjectId(cwd) {
  const rawEnv = typeof process.env.MAVEN_PROJECT_ID === 'string' ? process.env.MAVEN_PROJECT_ID.trim() : '';
  let envPid = null;
  if (rawEnv) {
    if (!UUID_RE.test(rawEnv)) return null;
    envPid = rawEnv;
  }

  const stRes = await runOp('system.status', {});
  const deviceId = stRes.ok && typeof stRes.data?.device_id === 'string' ? stRes.data.device_id : null;
  if (!deviceId) return null;

  const wsRes = await runOp('workspace.list', {});
  const items = wsRes.ok && Array.isArray(wsRes.data?.items) ? wsRes.data.items : [];
  const roots = new Map();
  for (const rec of items) {
    const data = rec?.data ?? rec;
    if (data?.device_id !== deviceId || typeof data.path !== 'string' ||
        !path.isAbsolute(data.path) || data.path === '/') continue;
    if (!roots.has(data.path)) roots.set(data.path, []);
    if (!data.detached) roots.get(data.path).push(rec);
  }

  if (typeof cwd === 'string' && cwd.trim() && path.isAbsolute(cwd)) {
    try {
      let cur = fs.realpathSync(cwd);
      const st0 = fs.statSync(cur);
      if (st0.isDirectory()) {
        while (true) {
          const active = roots.get(cur);
          if (active) {
            if (active.length !== 1) return null;
            const [rec] = active;
            const data = rec.data ?? rec;
            const pid = data.project_id ?? rec.project_id;
            if (typeof pid !== 'string' || !UUID_RE.test(pid) ||
                (rec.project_id !== undefined && rec.project_id !== pid) || (envPid && envPid !== pid)) return null;
            const st = fs.lstatSync(cur);
            return st.isDirectory() && Number.isSafeInteger(data.inode) && st.ino === data.inode ? pid : null;
          }
          const parent = path.dirname(cur);
          if (parent === cur) break;
          cur = parent;
        }
      }
    } catch {
      return null;
    }
  }
  return envPid;
}

export default function mavenContinuity(pi) {
  if (process.env.MAVEN_ROLE === 'worker') return;
  if (!hasValidBinding()) return;

  // Never re-submit recalled history, tool output or injected context as owner input.
  function submitCommand(command, args) {
    return pi.sendUserMessage(`MAVEN request: /${command} ${args}`.trimEnd(), {deliverAs: 'followUp'});
  }
  for (const command of ['review', 'approver', 'chat-only', 'plan-only']) {
    pi.registerCommand(command, {
      description: command.endsWith('-only') ? `Answer in /${command} mode` : `Use the maven-${command} skill`,
      handler: args => submitCommand(command, args || ''),
    });
  }

  // Session ID -> the compaction its restored context started from ('' before the first).
  const restored = new Map();
  const pendingRecallCommands = new Map();

  async function sessionInfo(ctx) {
    const harness_session_id = ctx.sessionManager?.getSessionId?.();
    if (typeof harness_session_id !== 'string' || !harness_session_id) return null;
    let project_id = null;
    let effective_target = TARGET_KIND;
    if (TARGET_KIND === 'workspace') {
      project_id = await resolveWorkspaceProjectId(ctx.cwd);
      if (!project_id) return null;
      effective_target = 'project';
    } else if (TARGET_KIND === 'project') {
      project_id = resolveExplicitProjectId();
      if (!project_id) return null;
    }
    return {
      target_kind: effective_target,
      project_id,
      harness: 'omp',
      harness_session_id,
      transcript_path: ctx.sessionManager?.getSessionFile?.() || null,
    };
  }

  // Tell the service this transcript grew. It reads in the background, so a wake during a wake only repeats once.
  const waking = new Map();
  function wake(info) {
    if (!info?.project_id || !info.transcript_path) return;
    const {project_id, harness, harness_session_id, transcript_path} = info;
    const current = waking.get(harness_session_id);
    if (current) {
      current.again = true;
      return current.done;
    }
    const state = {again: true};
    state.done = (async () => {
      while (state.again) {
        state.again = false;
        await runOp('turn.capture', {project_id, harness, harness_session_id, transcript_path});
      }
      waking.delete(harness_session_id);
    })();
    waking.set(harness_session_id, state);
    return state.done;
  }

  // What the model can still see natively: the latest compaction and the messages kept after it, or nothing after /clear.
  function nativeContext(ctx) {
    const branch = ctx.sessionManager?.getBranch?.() ?? [];
    const at = branch.findLastIndex(entry => entry.type === 'compaction' || entry.type === 'reset_boundary');
    if (branch[at]?.type === 'reset_boundary') return {context_id: branch[at].id};
    const kept = at < 0 ? 0 : branch.findIndex(entry => entry.id === branch[at].firstKeptEntryId);
    const live = branch.slice(kept < 0 ? at : kept);
    // A fork copies what was restored into the conversation it came from.
    const deliveries = live.filter(entry => entry.customType === 'maven.restore')
      .flatMap(entry => /^<!-- MAVEN_RESTORE_BEGIN delivery_id=(\S+)/m.exec(entry.content)?.[1] ?? []);
    return {context_id: branch[at]?.id ?? '', deliveries: deliveries.slice(-200),
      native_ids: live.filter(entry => entry.message?.role === 'user').slice(-20_000).map(entry => entry.id)};
  }

  // ctx.skills describes native registrations, not instructions read into the conversation.
  const skillName = /^(?=.{1,80}$)[a-z0-9]+(?:-[a-z0-9]+)*$/;
  const hash = text => createHash('sha256').update(text).digest('hex');
  let activeSession;
  let refresh = false;
  async function observe(ctx, project_id, read, registrations = ctx.skills) {
    if (ctx.agent?.kind === 'sub' || !path.isAbsolute(BIN)) return;
    const id = ctx.sessionManager?.getSessionId?.();
    if (!id) return;
    const session = hash(id);
    if (read && session !== activeSession) return;
    activeSession = session;
    const skills = [];
    for (const {name, filePath} of registrations ?? []) {
      if (!skillName.test(name) || !filePath) continue;
      if (!read) {
        skills.push({name, filePath});
        if (skills.length === 64) break;
      } else if ([`skill://${name}`, `skill://${name}/`, `skill://${name}/SKILL.md`, filePath].includes(read.input.path) ||
                 read.input.path.endsWith(`/${name}/SKILL.md`) ||
                 read.input.path.includes(`/local-releases/${name}/`)) {
        if (read.content?.length !== 1 || read.content[0].type !== 'text') return;
        const text = read.content[0].text;
        if (!text || text.length > 300000) return;
        const body = text.replace(/^\[Skill file: [^\n]+\]\r?\n/, '');
        const source = path.isAbsolute(read.input.path) ? read.input.path : filePath;
        skills.push({name, filePath: source, delivered: [hash(body), hash(body + '\n')]});
        break;
      }
    }
    if (read && !skills.length) return;
    // Never send a tool result, prompt, transcript or raw session identifier.
    const payload = {software: SOFTWARE, project_id, session, skills, reset: !read};
    await new Promise(resolve => {
      const python = path.join(path.dirname(BIN), 'python');
      const child = spawn(python, ['-IB', '-m', 'tools.maven.version_observations', ROOT],
        {stdio: ['pipe', 'ignore', 'ignore'], timeout: 1500});
      child.on('error', resolve);
      child.on('close', resolve);
      child.stdin.on('error', resolve);
      child.stdin.end(JSON.stringify(payload));
    });
  }
  for (const event of ['session_switch', 'session_clear', 'session_branch', 'session_tree', 'session_compact']) {
    pi.on(event, async (_event, ctx) => {
      const info = await sessionInfo(ctx);
      if (info?.transcript_path && fs.existsSync(info.transcript_path)) await wake(info);
      if (ctx.agent?.kind === 'sub') return;
      await observe(ctx, null).catch(() => {});
      refresh = true;
    });
  }
  pi.on('resources_discover', async (event, ctx) => {
    if (event.reason !== 'reload' || ctx.agent?.kind === 'sub') return;
    // Discovery precedes replacement of ctx.skills. Drop earlier proof until the new list is available.
    await observe(ctx, null, null, []).catch(() => {});
    refresh = true;
  });
  pi.on('tool_result', async (event, ctx) => {
    if (event.toolName !== 'read' || event.isError || !event.input?.path ||
        !/^(?:skill:\/\/|.*\/SKILL\.md$)/.test(event.input.path)) return;
    await observe(ctx, null, event).catch(() => {});
  });

  pi.on('session_start', async (_event, ctx) => {
    const info = await sessionInfo(ctx);
    await observe(ctx, info?.project_id ?? null).catch(() => {});
    // Whatever an interrupted run left unread is captured now.
    if (info?.transcript_path && fs.existsSync(info.transcript_path)) await wake(info);
  });

  pi.on('before_agent_start', async (event, ctx) => {
    if (event.reason === 'revive') return;
    const role = /^(?:MAVEN request: )?\/(?:maven-)?(review|approver)(?=\s|$)/.exec(event.prompt || '')?.[1];
    const blocks = [];
    if (role) blocks.push(`Follow the installed maven-${role} skill for this request. ` +
      (role === 'review' ? 'Report findings to the requester; no changes or memory saves unless explicitly requested.'
        : 'Only explicit user delegation grants scoped decisions. Log approvals and stand down on return.'));
    const info = await sessionInfo(ctx);
    if (refresh && ctx.agent?.kind !== 'sub') {
      refresh = false;
      await observe(ctx, info?.project_id ?? null).catch(() => {});
    }
    if (!info) return blocks.length ? {message: blocks[0]} : undefined;

    const recallCmd = pendingRecallCommands.get(info.harness_session_id);
    const native = nativeContext(ctx);
    // A subagent works from its own assignment. Restore once per context: at the start and after a compaction.
    const missing = ctx.agent?.kind !== 'sub' && restored.get(info.harness_session_id) !== native.context_id;
    if (info.project_id && (recallCmd || missing)) {
      const stats = await getContextStats(ctx, pi, event);
      if (recallCmd) {
        pendingRecallCommands.delete(info.harness_session_id);
        const rec = await runOp('memory.recall', {
          project_id: info.project_id,
          harness: 'omp',
          harness_session_id: info.harness_session_id,
          command: recallCmd,
          context_id: native.context_id,
          deliveries: native.deliveries,
          ...stats,
        });
        if (rec.data?.reserve_explanation) ctx.ui?.notify?.(rec.data.reserve_explanation, 'warning');
        if (rec.data?.rendered_context) blocks.push(rec.data.rendered_context);
        else ctx.ui?.notify?.(rec.ok ? 'MAVEN /recall found nothing new to add.' : 'MAVEN /recall is unavailable.', 'warning');
      } else {
        const res = await runOp('memory.restore', {
          project_id: info.project_id,
          harness: 'omp',
          harness_session_id: info.harness_session_id,
          ...native,
          ...stats,
        });
        if (res.ok) {
          restored.set(info.harness_session_id, native.context_id);
          if (res.data?.rendered_context) blocks.push(res.data.rendered_context);
          else if (res.data?.delivery_status === 'no_room') {
            ctx.ui?.notify?.('MAVEN restored nothing: this context has too little room left. Use a larger model window or fewer tools.',
              'warning');
          }
        }
      }
    }

    if (!blocks.length) return;
    return {message: {customType: 'maven.restore', content: blocks.join('\n\n'), display: true, attribution: 'agent'}};
  });

  const lastWake = new Map();
  pi.on('turn_end', async (_event, ctx) => {
    // A long run is saved as it goes, at most once a minute. The run never waits for it.
    const id = ctx.sessionManager?.getSessionId?.();
    if (Date.now() - (lastWake.get(id) ?? 0) < 60_000) return;
    lastWake.set(id, Date.now());
    sessionInfo(ctx).then(wake).catch(() => {});
  });
  // OMP can exit before an agent_end handler is done, as with --print. It waits for the shutdown handler.
  for (const event of ['agent_end', 'session_shutdown']) pi.on(event, async (_event, ctx) => {
    const info = await sessionInfo(ctx);
    if (info?.transcript_path && fs.existsSync(info.transcript_path)) await wake(info);
  });

  function describeStatus(data) {
    const [source] = data.capture ?? [];
    const latest = data.latest_delivery;
    const lines = [`${data.captured_turn_count} saved messages, ${data.working_memory_count} memory items in this project.`];
    if (!source) lines.push('This conversation has not been captured yet.');
    else {
      const states = {current: 'up to date', catching_up: `${source.bytes_behind} bytes behind`,
        partial: `${source.gaps.length} recorded gaps`, blocked: `stopped: ${source.reason}`};
      lines.push(`This conversation's capture: ${states[source.state] ?? source.state}.`);
      for (const gap of source.gaps.slice(0, 5)) lines.push(`Gap at byte ${gap.start}: ${gap.detail}`);
    }
    lines.push(latest ? `Last ${latest.delivery_kind}: ${latest.status}${latest.reason ? ` (${latest.reason})` : ''}, about ` +
      `${latest.delivered_tokens} tokens.` : 'Nothing restored into this conversation yet.');
    return lines.join('\n');
  }

  const recall = {
    description: 'Expand MAVEN project historical context (+30% default reserve-aware)',
    async handler(args, ctx) {
      const info = await sessionInfo(ctx);
      if (!info || !info.project_id) {
        ctx.ui?.notify?.('MAVEN /recall requires a bound project workspace or explicit canonical MAVEN_PROJECT_ID.', 'warning');
        return;
      }
      const cmd = `/recall ${args || ''}`.trim();
      if (cmd.toLowerCase() === '/recall status') {
        const res = await runOp('memory.status', {
          project_id: info.project_id,
          harness: 'omp',
          harness_session_id: info.harness_session_id,
        });
        ctx.ui?.notify?.(
          res.ok ? describeStatus(res.data) : 'MAVEN /recall status unavailable.',
          res.ok ? 'info' : 'warning',
        );
        return;
      }
      pendingRecallCommands.set(info.harness_session_id, cmd);
      ctx.ui?.notify?.(
        'MAVEN /recall queued for fresh policy-checked injection on the next turn (historical reference only, not owner input/approval).',
        'info',
      );
    },
  };
  pi.registerCommand('recall', recall);
  pi.registerCommand('maven-recall', recall);

  pi.registerCommand('memory-status', {
    description: 'Inspect MAVEN continuity capture, sync, and delivery status',
    async handler(_args, ctx) {
      const info = await sessionInfo(ctx);
      if (!info || !info.project_id) {
        ctx.ui?.notify?.('MAVEN memory status requires a bound project workspace or explicit MAVEN_PROJECT_ID.', 'warning');
        return;
      }
      const res = await runOp('memory.status', {
        project_id: info.project_id,
        harness: 'omp',
        harness_session_id: info.harness_session_id,
      });
      ctx.ui?.notify?.(
        res.ok ? describeStatus(res.data) : 'MAVEN memory status unavailable.',
        res.ok ? 'info' : 'warning',
      );
    },
  });
}
