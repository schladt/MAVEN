// Project reconciliation in System & Health: last verified review, latest attempt, launch and progress,
// plus how much of each local session has been captured. The service owns runs, checks and results.
import { div } from "gpui-kit";
import { h_flex, v_flex, Input, InputState } from "gpui-base";
import { canStart, chosenProjects, closeDiscuss, focusTerminal, goTo, lostReply, openDiscuss, pickerButton, scope, sessionQuery,
  sessionTitle, startOnce } from "./discuss.js";
import { ago, formatBytes, formatHumanValue, formatTimestamp, paginateSlice, pillButton, renderPager, statusBadge,
  textSize } from "./views.js";

const ALL = "all";
const PAGE = 25;
const STATES = {
  waiting: ["connecting", "Waiting"], running: ["connecting", "Running"], partial: ["partial", "Partial"],
  failed: ["failed", "Failed"], skipped: ["stopped", "Skipped"], cancelled: ["stopped", "Cancelled"],
  not_confirmed: ["held", "Not confirmed"], completed: ["verified", "Completed"],
};
const NEXT = {
  waiting: "Nothing yet. The review starts when the session is free.",
  running: "Follow the review in its session.",
  partial: "Resolve the reason above, then reconcile again.",
  failed: "Resolve the reason above, then reconcile again.",
  skipped: "Resolve the reason above, then reconcile again.",
  cancelled: "Reconcile again when you are ready. Changes already verified were kept.",
  not_confirmed: "Open the session and check what happened before starting another run.",
  completed: "None. Reconcile again after more work.",
};
const CAPTURE = {
  current: ["verified", "Current"], catching_up: ["connecting", "Catching up"], partial: ["partial", "Partial"],
  blocked: ["held", "Blocked"], none: ["stopped", "No local sessions"],
};
const HARNESS = { omp: "OMP", agy: "Antigravity" };

const isActive = attempt => attempt?.state === "waiting" || attempt?.state === "running";
const shortId = id => String(id).slice(0, 8);
// OMP session IDs start with the time, so sessions opened together differ only at the end.
const sessionId = id => `…${String(id).slice(-8)}`;
const exact = stamp => formatTimestamp(Date.parse(stamp));
const when = stamp => [ago(stamp), exact(stamp)].filter(Boolean).join(" · ");
const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
const keyOf = project => project ? project.project_id : ALL;
const pickerKey = key => `reconcile-${key}`;
const viewId = ctx => ctx.fixedProject ? `reconcile:${ctx.fixedProject}` : "reconcile";

export function newReconcile(ctx) {
  const rc = { data: null, error: "", at: 0, request: null, targets: null, tries: new Map(), notes: new Map(), busy: new Set(),
    open: new Set(), focus: null, learn: null, outcomes: null, page: 1, outcomePage: 1, capturePage: 1,
    input: InputState.new({ placeholder: "Search projects" }) };
  rc.input.on("change", (_e, cx) => { rc.page = 1; closeDiscuss(ctx); cx.notify(); });
  return rc;
}

// --- Status ---

export async function loadReconcile(ctx) {
  const rc = ctx.reconcile, session = ctx.client.sessionId, request = rc.request = {};
  const current = () => rc.request === request && session === ctx.client.sessionId;
  ctx.reconcilePollAt = Infinity;
  if (!rc.targets) {
    try {
      const { filters } = await ctx.client.request("ui.state.get", { ...scope(ctx), view_id: viewId(ctx) });
      rc.targets ??= filters?.targets || {};
    } catch { /* Without the saved choice, the picker opens. */ }
  }
  try {
    const data = await ctx.client.request("reconcile.overview", { ...scope(ctx), archived: Boolean(ctx.fixedProject || ctx.showArchived) });
    if (!current()) return;
    Object.assign(rc, { data, error: "", at: Date.now() });
    settle(ctx);
  } catch (err) {
    if (!current()) return;
    rc.error = String(err?.message ?? err);
  }
  schedule(ctx);
}

export function pollReconcile(ctx, cx) {
  // Elsewhere, only a run that has not shown its session yet needs following. Opening the view reloads it.
  if (ctx.currentActivity() !== "health" && !ctx.reconcile.focus && !ctx.reconcile.learn) {
    ctx.reconcilePollAt = Infinity;
    return;
  }
  ctx.reconcilePollAt = Infinity;
  ctx.polling++;
  cx.spawn(async inner => {
    await loadReconcile(ctx);
    ctx.polling--;
    ctx.notifyViewport(inner);
  });
}

function schedule(ctx) {
  const { data, error } = ctx.reconcile;
  const active = data?.batch?.active || data?.projects.some(p => isActive(p.latest));
  const behind = data?.projects.some(p => p.coverage?.state === "catching_up");
  ctx.reconcilePollAt = active && !error ? Date.now() + 2000 : active || behind || error ? Date.now() + 15000 : Infinity;
}

function findRun(data, id) {
  if (!id) return null;
  if (data.batch?.id === id) return { active: data.batch.active, session: data.batch };
  const attempt = data.projects.find(p => p.latest?.run === id)?.latest;
  return attempt ? { active: isActive(attempt), session: attempt.session } : null;
}

// Finish what a start left open: go to a new session once it exists, and remember who it is.
function settle(ctx) {
  const rc = ctx.reconcile;
  for (const tries of rc.tries.values()) {
    if (findRun(rc.data, tries.id)?.active === false) tries.request = tries.id = null;
  }
  const started = findRun(rc.data, rc.focus);
  if (started?.session?.address) {
    rc.focus = null;
    goTo(ctx, started.session.address);
  } else if (started && !started.active) rc.focus = null;
  const learned = rc.learn && findRun(rc.data, rc.learn.run);
  if (learned?.session?.session_id) {
    const { key } = rc.learn;
    rc.learn = null;
    remember(ctx, key, learned.session);
  } else if (learned && !learned.active) rc.learn = null;
}

function applyRun(ctx, run) {
  const rc = ctx.reconcile;
  if (rc.data) {
    const attempts = new Map(run.projects.map(a => [a.project_id, a]));
    rc.data = { ...rc.data, batch: run.all ? run : rc.data.batch,
      projects: rc.data.projects.map(p => attempts.has(p.project_id) ? { ...p, latest: attempts.get(p.project_id) } : p) };
  }
  ctx.reconcilePollAt = Date.now() + 1000;
}

// --- Launch ---

// Only an explicit choice gets here. Merge with what another window of this panel saved.
async function remember(ctx, key, { device_id, harness, session_id, address, name, machine }) {
  const rc = ctx.reconcile, target = { device_id, harness, session_id, address, name, machine: machine || "" };
  rc.targets = { ...rc.targets, [key]: target };
  const view = { ...scope(ctx), view_id: viewId(ctx) };
  try {
    const { filters } = await ctx.client.request("ui.state.get", view);
    await ctx.client.request("ui.state.save", { ...view, filters: { ...filters, targets: { ...filters?.targets, [key]: target } } });
  } catch (err) {
    ctx.statusNotice = `The run is not affected, but this session choice was not saved: ${String(err?.message ?? err)}`;
  }
}

function started(ctx, key, run, body) {
  const rc = ctx.reconcile;
  applyRun(ctx, run);
  if (run.all) rc.outcomes = null;
  if (run.existing) {
    rc.notes.set(key, "Already being reconciled. Showing that run; no second one was started.");
  } else if (body.session) {
    remember(ctx, key, { ...body.session, machine: run.machine });
  } else if (run.session_id) {
    remember(ctx, key, run);
  } else rc.learn = { run: run.id, key };
  if (run.address) goTo(ctx, run.address);
  else rc.focus = run.id;
}

function triesFor(rc, key) {
  if (!rc.tries.has(key)) rc.tries.set(key, {});
  return rc.tries.get(key);
}

export function reconcileJob(ctx, project) {
  const key = keyOf(project);
  return {
    ...(project ? { projects: [key] } : { all: true }), action: "reconcile", tries: triesFor(ctx.reconcile, key),
    title: project ? `Reconcile ${project.title} (${shortId(key)})` : `Reconcile all ${ctx.reconcile.data.eligible} active projects`,
    started: (run, body) => { ctx.reconcile.notes.delete(key); started(ctx, key, run, body); },
  };
}

// One click: the remembered conversation is checked again first. Any doubt reopens the picker, never another session.
export function repeatRun(ctx, project, cx) {
  const rc = ctx.reconcile, key = keyOf(project), target = rc.targets?.[key];
  if (!target || rc.busy.has(key) || !canStart(ctx)) return;
  const job = reconcileJob(ctx, project), name = sessionTitle(target);
  const choose = (reason, inner) => {
    if (ctx.client.isConnected() && ctx.currentActivity() === "health") openDiscuss(ctx, pickerKey(key), job, inner, reason);
    else rc.notes.set(key, reason);
  };
  rc.busy.add(key);
  rc.notes.delete(key);
  closeDiscuss(ctx);
  cx.notify();
  cx.spawn(async inner => {
    try {
      let sessions;
      try {
        ({ sessions } = await ctx.client.request("discussion.sessions", { ...scope(ctx), ...sessionQuery(job), device_id: target.device_id }));
      } catch (err) {
        return choose(`Could not check ${name}. ${String(err?.message ?? err)} Nothing was started.`, inner);
      }
      const live = sessions.find(s => s.harness === target.harness && s.session_id === target.session_id);
      if (!live) {
        const replaced = sessions.some(s => s.address === target.address);
        return choose(`${name} ${replaced ? "now holds a different conversation" : "closed"}. Nothing was started. Choose a session.`, inner);
      }
      if (live.disabled) return choose(`${name}: ${live.disabled} Nothing was started. Choose a session.`, inner);
      const body = { session: { device_id: live.device_id, harness: live.harness, session_id: live.session_id, address: live.address, name: target.name } };
      const run = await startOnce(ctx, job.tries, "reconcile.start", { ...scope(ctx), ...chosenProjects(job), ...body });
      started(ctx, key, run, body);
    } catch (err) {
      if (lostReply(err)) rc.notes.set(key, "MAVEN did not reply, so the run may have started. Click again to repeat the same request; it cannot start twice.");
      else choose(String(err.message), inner);
    } finally {
      rc.busy.delete(key);
      ctx.notifyViewport(inner);
    }
  });
}

export function cancelRun(ctx, key, id, cx) {
  const rc = ctx.reconcile;
  if (rc.busy.has(key)) return;
  rc.busy.add(key);
  rc.notes.delete(key);
  cx.notify();
  cx.spawn(async inner => {
    try {
      applyRun(ctx, await ctx.client.request("reconcile.cancel", { id, ...scope(ctx) }));
    } catch (err) {
      rc.notes.set(key, `Not confirmed as cancelled: ${String(err?.message ?? err)}`);
      ctx.reconcilePollAt = Date.now() + 1000;
    } finally {
      rc.busy.delete(key);
      ctx.notifyViewport(inner);
    }
  });
}

// --- Views ---

const text = (t, value, color = t.muted) => div().w_full().min_w(0).text_size(textSize(11.5)).text_color(color).child(value);
const card = (t, m) => v_flex().w_full().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border);
const heading = (t, label) => div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child(label);
const actions = () => h_flex().w_full().gap(6).items_center().flex_wrap();
const badge = (t, [status, label]) => statusBadge(t, status, label);

function where(project) {
  const { workspace } = project;
  return [workspace ? workspace.path : "No workspace folder", workspace?.device, `ID ${shortId(project.project_id)}`].filter(Boolean).join(" · ");
}

function sessionLine(session) {
  return `${sessionTitle(session)} · ${HARNESS[session.harness] || session.harness}`;
}

export function visibleProjects(ctx) {
  const { data, input } = ctx.reconcile;
  const words = String(input.value?.() || "").trim().toLowerCase().split(/\s+/).filter(Boolean);
  return (data?.projects || []).filter(p => {
    if (!ctx.fixedProject && !ctx.showArchived && p.archived) return false;
    const found = [p.title, p.project_id, p.workspace?.path, p.workspace?.device].join(" ").toLowerCase();
    return words.every(word => found.includes(word));
  });
}

// A batch that left any project unfinished is never shown as a success.
export function batchState(batch) {
  const complete = batch.projects.length >= batch.count && batch.projects.every(p => p.state === "completed");
  return batch.state === "completed" && !complete ? "partial" : batch.state;
}

function launchButtons(ctx, t, project, blocked) {
  const rc = ctx.reconcile, key = keyOf(project), target = rc.targets?.[key], busy = rc.busy.has(key);
  const label = project ? "Reconcile" : `Reconcile all (${rc.data.eligible})`;
  const options = { disabled: Boolean(blocked) || busy, hint: blocked || null };
  if (!target) return [pickerButton(ctx, t, pickerKey(key), `${label}…`, reconcileJob(ctx, project), options)];
  return [
    pillButton(t, `${pickerKey(key)}-repeat`, busy ? "Checking session…" : label, (_e, cx) => repeatRun(ctx, project, cx), { primary: true, ...options }),
    div().min_w(0).text_size(textSize(11.5)).text_color(t.muted)
      .child(`${sessionTitle(target)} · Runs on ${target.machine || rc.data.device || "this machine"}`),
    pickerButton(ctx, t, pickerKey(key), "Change session", reconcileJob(ctx, project), options),
  ];
}

function runButtons(ctx, t, key, id, session, cancel) {
  return [
    session?.address && pillButton(t, `${pickerKey(key)}-open`, "Open session", () => focusTerminal(session.address)),
    cancel && canStart(ctx) && pillButton(t, `${pickerKey(key)}-cancel`, "Cancel", (_e, cx) => cancelRun(ctx, key, id, cx),
      { disabled: ctx.reconcile.busy.has(key), hint: "Stops further work. Changes already verified are kept." }),
  ].filter(Boolean);
}

function attemptLines(t, attempt) {
  const host = attempt.session?.machine;
  return [
    actions().child(badge(t, STATES[attempt.state] || ["held", formatHumanValue(attempt.state)]))
      .child(div().min_w(0).text_size(textSize(11.5)).text_color(t.muted)
        .child([attempt.detail || formatHumanValue(attempt.reason || ""), when(attempt.finished_at || attempt.started_at || "")]
          .filter(part => part && part !== "none" && part !== "Unknown").join(" "))),
    attempt.stale && text(t, `Last known state. ${host || "Its machine"} is not answering, so this may have changed.`, t.blocked),
  ].filter(Boolean);
}

function outcomes(ctx, t, batch) {
  const rc = ctx.reconcile;
  const pg = paginateSlice(batch.projects, rc.outcomePage, PAGE);
  const pager = renderPager(t, "reconcile-outcomes", pg, (page, cx) => { rc.outcomePage = page; cx.notify(); }, "projects");
  return v_flex().w_full().gap(4)
    .children(pg.items.map(a => v_flex().w_full().gap(2).px(8).py(5).rounded(6).bg(t.raised)
      .child(text(t, `${a.title} · ID ${shortId(a.project_id)}`, t.foreground)).children(attemptLines(t, a))))
    .when(Boolean(pager), el => el.child(pager));
}

function batchPanel(ctx, t, batch) {
  const rc = ctx.reconcile, state = batchState(batch);
  const count = test => batch.projects.filter(test).length;
  const progress = batch.active ? `${count(a => !isActive(a))} of ${batch.count} finished` : `${count(a => a.state === "completed")} of ${batch.count} completed`;
  const tally = Object.keys(STATES).map(s => [s, count(a => a.state === s)]).filter(([, n]) => n)
    .map(([s, n]) => `${n} ${STATES[s][1].toLowerCase()}`).join(" · ");
  const open = rc.outcomes ?? state !== "completed";
  return v_flex().w_full().gap(5)
    .child(actions().child(badge(t, STATES[state] || ["held", formatHumanValue(state)]))
      .child(div().min_w(0).text_size(textSize(11.5)).text_color(t.foreground).child(`Latest batch: ${progress}`)))
    .child(text(t, [tally, sessionLine(batch), `Runs on ${batch.machine || rc.data.device || "this machine"}`].filter(Boolean).join(" · ")))
    .when(Boolean(batch.detail) && !["done", "delivered"].includes(batch.reason), el => el.child(text(t, batch.detail)))
    .child(actions().children(runButtons(ctx, t, ALL, batch.id, batch, batch.can_cancel))
      .child(pillButton(t, "reconcile-outcomes", open ? "Hide outcomes" : `Show outcomes (${batch.projects.length})`,
        (_e, cx) => { rc.outcomes = !open; cx.notify(); })))
    .when(open, el => el.child(outcomes(ctx, t, batch)));
}

// Earlier versions counted new tasks as updated ones, so their results have no separate number.
const countLine = c => c && [c.tasks_created != null && plural(c.tasks_created, "missing task recovered", "missing tasks recovered"),
  plural(c.tasks_updated || 0, "task updated", "tasks updated"), plural(c.proposals || 0, "knowledge proposal"),
  plural(c.conflicts || 0, "conflict"), plural(c.open_questions || 0, "open question")].filter(Boolean).join(" · ");

const coverageLine = c => c && [(CAPTURE[c.state] || [, formatHumanValue(c.state)])[1],
  c.bytes_behind > 0 && `${formatBytes(c.bytes_behind)} not read yet`,
  c.captured_through && c.state !== "none" && `captured through ${exact(c.captured_through)}`,
  c.withheld > 0 && `${plural(c.withheld, "item")} withheld by the sharing policy`].filter(Boolean).join(" · ");

function projectDetails(ctx, t, project) {
  const { last, latest, coverage } = project;
  const gaps = (coverage?.sessions || []).flatMap(s => s.gaps.map(g => ({ ...g, session: s })));
  const facts = (label, r) => [
    r.session && `${label} session: ${sessionLine(r.session)}`,
    r.reviewed_through && `${label} reviewed through: ${exact(r.reviewed_through)}`,
    r.counts && `${label} result: ${countLine(r.counts)}`,
    r.coverage && `${label} coverage: ${coverageLine(r.coverage)}`,
    ...(r.questions || []).map(q => `Question for you: ${q}`),
  ];
  const lines = [
    `Project ID: ${project.project_id}`,
    ...(last ? [`Last verified success: ${formatTimestamp(last.finished_at)} on ${last.device}`, ...facts("Success", last)] : []),
    ...(latest ? [latest.started_at && `Latest attempt started: ${formatTimestamp(latest.started_at)}`,
      latest.finished_at && `Latest attempt finished: ${formatTimestamp(latest.finished_at)}`, ...facts("Attempt", latest)] : []),
    `Capture now: ${coverageLine(coverage) || "Unavailable"}`,
    ...(coverage ? [`Unresolved gaps: ${gaps.length || "none"}`] : []),
    ...gaps.slice(0, 20).map(g => `${HARNESS[g.session.harness] || g.session.harness} ${sessionId(g.session.session_id)}, bytes ${g.start}–${g.end ?? "?"}: ${g.detail || formatHumanValue(g.reason)}`),
    gaps.length > 20 && `${gaps.length - 20} more gaps not shown.`,
    `Next step: ${project.error ? "Refresh. If this stays unavailable, check the MAVEN service." : latest ? NEXT[latest.state] || "Open the session." : "Reconcile when you want this project reviewed."}`,
  ].filter(Boolean);
  return v_flex().w_full().gap(3).p(8).rounded(6).bg(t.surface).children(lines.map(line => text(t, line)));
}

function projectRow(ctx, t, project) {
  const rc = ctx.reconcile, key = project.project_id, { last, latest, error } = project;
  const active = isActive(latest), batched = active && latest.run === rc.data.batch?.id, open = rc.open.has(key);
  const blocked = rc.error ? "Status could not be refreshed. Refresh first."
    : error ? "Status is unavailable. Refresh first."
    : project.archived ? "Archived projects are not reconciled."
    : project.state !== "active" ? "Only active projects can be reconciled." : null;
  // A run on a machine that stopped answering must not block a new one elsewhere.
  const buttons = [...((!active || latest.stale) && canStart(ctx) ? launchButtons(ctx, t, project, blocked) : []),
    ...(latest && latest.state !== "completed" ? runButtons(ctx, t, key, latest.run, latest.session, active && !batched) : [])];
  return v_flex().id(`reconcile-row-${key}`).w_full().flex_none().gap(4).px(8).py(7).rounded(6).bg(t.raised)
    .child(div().w_full().min_w(0).text_size(textSize(12.5)).font_medium().text_color(t.foreground)
      .child(project.archived ? `${project.title} (Archived)` : project.title))
    .child(text(t, where(project)))
    .child(text(t, `Last reconciled: ${error ? "Unavailable" : last ? `${when(last.finished_at)} · ${last.device}` : "No verified run"}`,
      last && !error ? t.foreground : t.muted))
    .when(Boolean(error), el => el.child(text(t, "Latest attempt: Unavailable")))
    .when(!error && !latest, el => el.child(text(t, "Latest attempt: Not started")))
    .when(!error && Boolean(latest), el => el.child(text(t, `Latest attempt${batched ? ", part of Reconcile all" : ""}:`)).children(attemptLines(t, latest)))
    .child(actions().children(buttons)
      .child(pillButton(t, `${pickerKey(key)}-details`, open ? "Hide details" : "Details",
        (_e, cx) => { if (!rc.open.delete(key)) rc.open.add(key); cx.notify(); })))
    .when(rc.notes.has(key), el => el.child(text(t, rc.notes.get(key), t.blocked)))
    .when(open, el => el.child(projectDetails(ctx, t, project)));
}

function captureRow(t, { project, session }) {
  const badges = CAPTURE[session.state] || ["held", formatHumanValue(session.state)];
  const gaps = session.gaps?.length || 0;
  const facts = [
    session.bytes_behind > 0 ? `${formatBytes(session.bytes_behind)} not read yet` : session.state === "current" && "Up to date",
    session.last_captured_at ? `last captured ${when(session.last_captured_at)}` : "nothing captured yet",
    session.recovering_until != null && "recovering earlier history",
    gaps > 0 && `${plural(gaps, "unread range")}, listed in the project’s details`,
    session.duplicates_skipped > 0 && `${plural(session.duplicates_skipped, "duplicate")} skipped`,
    session.excluded > 0 && `${plural(session.excluded, "private or tool entry", "private or tool entries")} left out`,
  ].filter(Boolean).join(" · ");
  return v_flex().w_full().flex_none().gap(3).px(8).py(6).rounded(6).bg(t.raised)
    .child(actions().child(badge(t, badges)).child(div().min_w(0).text_size(textSize(11.5)).text_color(t.foreground)
      .child(`${project.title} · ${HARNESS[session.harness] || session.harness} ${sessionId(session.session_id)}`)))
    .child(text(t, facts))
    .when(Boolean(session.reason), el => el.child(text(t, formatHumanValue(session.reason), t.blocked)));
}

function capturePanel(ctx, t, m) {
  const rc = ctx.reconcile;
  const projects = rc.data.projects.filter(p => !p.archived || ctx.fixedProject);
  const unread = projects.filter(p => !p.coverage).length;
  const rows = projects.flatMap(project => (project.coverage?.sessions || []).map(session => ({ project, session })))
    .sort((a, b) => (a.session.state === "current") - (b.session.state === "current"));
  const tally = Object.entries(CAPTURE).map(([s, [, label]]) => [label, rows.filter(r => r.session.state === s).length])
    .filter(([, n]) => n).map(([label, n]) => `${n} ${label.toLowerCase()}`).join(" · ");
  const pg = paginateSlice(rows, rc.capturePage, PAGE);
  const pager = renderPager(t, "reconcile-capture", pg, (page, cx) => { rc.capturePage = page; cx.notify(); }, "sessions");
  return card(t, m).child(heading(t, "SESSION CAPTURE"))
    .child(text(t, `How much of each session on ${rc.data.device || "this machine"} MAVEN has saved. Capture runs by itself; reconciling is not needed for it.`))
    .when(Boolean(tally), el => el.child(text(t, tally, t.foreground)))
    .when(!rows.length && !unread, el => el.child(text(t, "No local sessions to capture yet.")))
    .when(unread > 0, el => el.child(text(t, `Capture status unavailable for ${plural(unread, "project")}.`, t.blocked)))
    .children(pg.items.map(row => captureRow(t, row)))
    .when(Boolean(pager), el => el.child(pager));
}

function allPanel(ctx, t) {
  const rc = ctx.reconcile, { eligible, batch } = rc.data;
  const blocked = rc.error ? "Status could not be refreshed. Refresh first." : !eligible ? "There are no active projects to reconcile." : null;
  return v_flex().w_full().gap(6)
    .when((!batch?.active || batch.projects.some(a => a.stale)) && canStart(ctx), el => el.child(actions().children(launchButtons(ctx, t, null, blocked))))
    .child(text(t, `All covers ${plural(eligible, "active project")}, reviewed one at a time in one Nexus session. Search does not change that.`))
    .when(rc.notes.has(ALL), el => el.child(text(t, rc.notes.get(ALL), t.blocked)))
    .when(Boolean(batch), el => el.child(batchPanel(ctx, t, batch)));
}

export function renderReconcile(ctx, t, m) {
  const rc = ctx.reconcile, { data } = rc;
  const panel = card(t, m).child(heading(t, "PROJECT RECONCILIATION"));
  if (!data) {
    return panel.child(text(t, rc.error ? `Unavailable: ${rc.error} Use Refresh to try again.` : "Loading project status…", rc.error ? t.blocked : t.muted));
  }
  const found = visibleProjects(ctx), pg = paginateSlice(found, rc.page, PAGE);
  const pager = renderPager(t, "reconcile-projects", pg, (page, cx) => { rc.page = page; closeDiscuss(ctx); cx.notify(); }, "projects");
  const offline = !ctx.client.isConnected();
  return v_flex().w_full().gap(m.gap + 4)
    .child(panel
      .when(Boolean(rc.error) || offline, el => el.child(text(t,
        `Unavailable: ${rc.error || "not connected to MAVEN."} Showing status from ${formatTimestamp(rc.at)}.`, t.blocked)))
      .when(!offline && ctx.client.scope === "ui.read", el => el.child(text(t, "Read-only view: you can check status, but not start or cancel a run.")))
      .when(!ctx.fixedProject, el => el.child(allPanel(ctx, t))
        .child(Input.new(rc.input).w_full().h(textSize(28)).px(8).rounded(5).border_1().border_color(t.input).bg(t.background)
          .text_size(textSize(12)).text_color(t.foreground)))
      .when(!found.length, el => el.child(text(t, data.projects.length ? "No matching projects." : "No projects to show.")))
      .children(pg.items.map(project => projectRow(ctx, t, project)))
      .when(Boolean(pager), el => el.child(pager)))
    .child(capturePanel(ctx, t, m));
}
