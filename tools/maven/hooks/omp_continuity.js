// MAVEN OMP native continuity & G7 discussion extension (template).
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
const DELIVERY_MARKER_RE = /delivery_id=([A-Za-z0-9._:-]+)/g;

const PERMITTED_OPS = new Set([
  'system.status',
  'workspace.list',
  'turn.capture',
  'turn.compact',
  'memory.restore',
  'memory.recall',
  'memory.confirm_delivery',
  'memory.status',
  'discussion.pending',
  'discussion.received',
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

async function getContextStats(ctx, pi, event, discussion) {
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
  stats.pending_tokens = estimateTokens(event.prompt) + estimateTokens(discussion) + 32;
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

// Local transcript marker scan for global Nexus sessions (no project turn.capture).
// Refuses symlinks and non-sessions paths.
function scanNexusTranscriptMarkers(transcriptPath) {
  const markers = new Set();
  if (typeof transcriptPath !== 'string' || !transcriptPath.endsWith('.jsonl') || !transcriptPath.includes('/sessions/')) {
    return markers;
  }
  try {
    const st = fs.lstatSync(transcriptPath);
    if (!st.isFile() || st.isSymbolicLink() || st.nlink !== 1 || st.size > 32 * 1024 * 1024) return markers;
    const raw = fs.readFileSync(transcriptPath, 'utf8');
    let m;
    DELIVERY_MARKER_RE.lastIndex = 0;
    while ((m = DELIVERY_MARKER_RE.exec(raw)) !== null) {
      markers.add(m[1]);
    }
  } catch {
    return new Set();
  }
  return markers;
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

  const sessionRestored = new Set();
  const pendingRecallCommands = new Map();
  const pendingDeliveries = new Map();
  const pendingDiscussions = new Map();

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

  function queuePendingDelivery(sessionId, deliveryId, projectionEpoch, policyDigest) {
    if (!deliveryId) return;
    const list = pendingDeliveries.get(sessionId) || [];
    list.push({
      delivery_id: deliveryId,
      projection_epoch: typeof projectionEpoch === 'number' ? projectionEpoch : null,
      policy_digest: policyDigest || null,
    });
    pendingDeliveries.set(sessionId, list);
  }

  function queuePendingDiscussion(sessionId, handoff) {
    if (!handoff?.delivery_id || !handoff?.handoff_id) return;
    const list = pendingDiscussions.get(sessionId) || [];
    list.push({
      delivery_id: handoff.delivery_id,
      handoff_id: handoff.handoff_id,
      projection_epoch: typeof handoff.projection_epoch === 'number' ? handoff.projection_epoch : null,
      policy_digest: handoff.policy_digest || null,
      loaded_ids: Array.isArray(handoff.loaded_ids) ? handoff.loaded_ids : [],
      row_numbers: Array.isArray(handoff.row_numbers) ? handoff.row_numbers : [],
    });
    pendingDiscussions.set(sessionId, list);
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
    if (!info || !info.project_id) return;
    const st = await runOp('memory.status', {
      project_id: info.project_id,
      harness: 'omp',
      harness_session_id: info.harness_session_id,
    });
    if (!st.ok) return;
    ctx.ui?.notify?.(
      `MAVEN continuity ready (epoch ${st.data?.projection_epoch ?? 0}; restore runs fresh before first turn)`,
      'info',
    );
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

    // Reserve room for the same turn's independently requested discussion before packing history.
    const discArgs = {
      target_kind: info.target_kind,
      harness: 'omp',
      harness_session_id: info.harness_session_id,
    };
    if (info.project_id) discArgs.project_id = info.project_id;
    const disc = await runOp('discussion.pending', discArgs);
    const hasDiscussion = disc.ok && disc.data?.bound && Array.isArray(disc.data.handoffs) && disc.data.handoffs.length > 0;
    const discussion = hasDiscussion ? disc.data.rendered_context : null;

    const recallCmd = pendingRecallCommands.get(info.harness_session_id);
    if (info.project_id && (recallCmd || !sessionRestored.has(info.harness_session_id))) {
      const stats = await getContextStats(ctx, pi, event, discussion);
      if (recallCmd) {
        pendingRecallCommands.delete(info.harness_session_id);
        const rec = await runOp('memory.recall', {
          project_id: info.project_id,
          harness: 'omp',
          harness_session_id: info.harness_session_id,
          command: recallCmd,
          ...stats,
        });
        if (rec.ok && rec.data?.delivery_id) {
          if (rec.data.reserve_explanation) ctx.ui?.notify?.(rec.data.reserve_explanation, 'warning');
          if (!rec.data.rendered_context) {
            await runOp('memory.confirm_delivery', {
              delivery_id: rec.data.delivery_id,
              confirmed: false,
              confirmation_source: 'omp_extension',
              expected_projection_epoch: rec.data.projection_epoch,
              expected_policy_digest: rec.data.policy_digest || null,
              reason: rec.data.reserve_explanation || 'no_content_injected',
            });
          } else {
            queuePendingDelivery(
              info.harness_session_id,
              rec.data.delivery_id,
              rec.data.projection_epoch,
              rec.data.policy_digest,
            );
            blocks.push(rec.data.rendered_context);
          }
        }
      } else {
        const res = await runOp('memory.restore', {
          project_id: info.project_id,
          harness: 'omp',
          harness_session_id: info.harness_session_id,
          ...stats,
        });
        if (res.ok && res.data?.delivery_id) {
          sessionRestored.add(info.harness_session_id);
          if (!res.data.rendered_context) {
            if (res.data.native_context_preserved) {
              ctx.ui?.notify?.(
                'MAVEN restore skipped: insufficient context room. Use a larger model window or explicitly choose a shorter system prompt and fewer tools. --no-tools disables extensions.',
                'warning',
              );
            }
            await runOp('memory.confirm_delivery', {
              delivery_id: res.data.delivery_id,
              confirmed: false,
              confirmation_source: 'omp_extension',
              expected_projection_epoch: res.data.projection_epoch,
              expected_policy_digest: res.data.policy_digest || null,
              reason: res.data.native_context_preserved
                ? 'native_context_preserved_no_injection'
                : 'no_missing_context_to_inject',
            });
          } else {
            queuePendingDelivery(
              info.harness_session_id,
              res.data.delivery_id,
              res.data.projection_epoch,
              res.data.policy_digest,
            );
            blocks.push(res.data.rendered_context);
          }
        }
      }
    }

    if (hasDiscussion) {
      for (const h of disc.data.handoffs) {
        queuePendingDiscussion(info.harness_session_id, h);
      }
      if (discussion) blocks.push(discussion);
    }

    if (!blocks.length) return;
    return { message: blocks.join('\n\n') };
  });

  pi.on('agent_end', async (_event, ctx) => {
    const info = await sessionInfo(ctx);
    if (!info) return;
    const pending = pendingDeliveries.get(info.harness_session_id) || [];
    pendingDeliveries.delete(info.harness_session_id);
    const pendingDisc = pendingDiscussions.get(info.harness_session_id) || [];
    pendingDiscussions.delete(info.harness_session_id);

    let confirmedSet = new Set();
    if (info.transcript_path && info.project_id) {
      const cap = await runOp('turn.capture', {
        project_id: info.project_id,
        harness: 'omp',
        harness_session_id: info.harness_session_id,
        transcript_path: info.transcript_path,
      });
      if (cap.ok && Array.isArray(cap.data?.confirmed_deliveries)) {
        confirmedSet = new Set(cap.data.confirmed_deliveries);
      }
    } else if (info.transcript_path && info.target_kind === 'nexus') {
      confirmedSet = scanNexusTranscriptMarkers(info.transcript_path);
    }

    for (const item of pending) {
      const verified = confirmedSet.has(item.delivery_id);
      await runOp('memory.confirm_delivery', {
        delivery_id: item.delivery_id,
        confirmed: verified,
        confirmation_source: verified ? 'omp_transcript_verified' : 'omp_extension',
        expected_projection_epoch: item.projection_epoch,
        expected_policy_digest: item.policy_digest,
        reason: verified ? null : 'delivery_marker_not_verified_in_omp_transcript',
      });
    }

    // Issue discussion.received ONLY with exact transcript evidence; display actual source/count/rows.
    for (const item of pendingDisc) {
      const verified = confirmedSet.has(item.delivery_id);
      const rcptArgs = {
        delivery_id: item.delivery_id,
        handoff_id: item.handoff_id,
        harness: 'omp',
        harness_session_id: info.harness_session_id,
        confirmed: verified,
        confirmation_source: verified ? 'omp_transcript_verified' : 'omp_extension',
        expected_projection_epoch: item.projection_epoch,
        expected_policy_digest: item.policy_digest,
        loaded_ids: item.loaded_ids,
        row_numbers: item.row_numbers,
        reason: verified ? null : 'discussion_marker_not_verified_in_omp_transcript',
      };
      if (info.project_id) rcptArgs.project_id = info.project_id;
      const rcpt = await runOp('discussion.received', rcptArgs);
      if (rcpt.ok && rcpt.data?.confirmed && rcpt.data?.display_summary) {
        ctx.ui?.notify?.(rcpt.data.display_summary, 'info');
      } else if (rcpt.ok && rcpt.data?.display_summary) {
        ctx.ui?.notify?.(rcpt.data.display_summary, 'warning');
      }
    }
  });

  pi.on('session_before_compact', async (event, ctx) => {
    const info = await sessionInfo(ctx);
    if (!info || !info.project_id) return;
    const stats = await getContextStats(ctx, pi);
    if (info.transcript_path) {
      await runOp('turn.capture', {
        project_id: info.project_id,
        harness: 'omp',
        harness_session_id: info.harness_session_id,
        transcript_path: info.transcript_path,
      });
    }
    const compact = await runOp('turn.compact', {
      project_id: info.project_id,
      harness: 'omp',
      harness_session_id: info.harness_session_id,
      summary_text: event?.summary || '',
      occupancy_before: stats.current_utilization_pct ?? null,
      occupancy_after: null,
      model_window: stats.model_window,
    });
    if (compact.ok && compact.data?.should_reinject && compact.data?.essential_context) {
      queuePendingDelivery(
        info.harness_session_id,
        compact.data.recovery_delivery_id,
        compact.data.projection_epoch,
        compact.data.policy_digest,
      );
      return { additionalContext: compact.data.essential_context };
    }
  });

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
          res.ok ? JSON.stringify(res.data) : 'MAVEN /recall status unavailable.',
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

  pi.registerCommand('discuss-pull', {
    description: 'Check pending UI discussion handoffs for this verified session',
    async handler(_args, ctx) {
      const info = await sessionInfo(ctx);
      if (!info) {
        ctx.ui?.notify?.('MAVEN /discuss-pull requires explicit session binding.', 'warning');
        return;
      }
      ctx.ui?.notify?.(
        'Pending UI discussion handoffs for this bound session will be fetched fresh before your next turn.',
        'info',
      );
    },
  });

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
        res.ok ? JSON.stringify(res.data) : 'MAVEN memory status unavailable.',
        res.ok ? 'info' : 'warning',
      );
    },
  });
}
