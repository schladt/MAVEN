// Refined dark charcoal & restrained cyan/teal views for MAVEN // NEXUS.
// Supports daily work & system ops against real runtime UI contracts:
// - Today: pinned focus (focus.save), plan & capacity, quick task start/complete/reopen, commitments
// - Frozen Inbox: inbox.open, stable row numbers, filters, bulk inbox.decide (read/unread/keep/trash/move/associate),
//   inbox.preview (owner-control notice), inbox.rule_list
// - Calendar: day/week/date navigation, overlays, hidden-calendar toggle, hide_mirrors, freshness & conflicts
// - Projects & Tasks: project creation (project.save), task CRUD/due/blockers/reopen/focus/history jump
// - Knowledge & Inventory: knowledge search/list/propose (knowledge.save), inventory global/project/health/conflicts, workspaces
// - Workforce: runtime workers & Herdr native terminal agents
// - Machines & Transport: machine.list, machine.health, machine.diagnose, machine.status, peer.status, peer.conflicts
// - Activity & Undo: changes.read log, record revision history, activity.undo preview only,
//   operation.lookup, effects/jobs summary
// - System & Health: session boundary, capabilities, held notices, background services
// - Settings: runtime root & reconnect/ping test, persisted non-sensitive UI preferences, catalog/vault/recovery status
// Zero raw JSON output and zero [object Object].

import { div } from "gpui-kit";
import { h_flex, v_flex, Input } from "gpui-base";

export const ACTIVITIES = [
  { id: "today", label: "Today", glyph: "◈", projections: ["projects", "tasks", "plan", "calendar", "health"] },
  { id: "inbox", label: "Inbox", glyph: "✉", projections: ["inbox", "projects", "health"] },
  { id: "calendar", label: "Calendar", glyph: "▦", projections: ["calendar", "health"] },
  { id: "projects", label: "Projects & Tasks", glyph: "▤", projections: ["projects", "tasks", "health"] },
  { id: "knowledge", label: "Knowledge & Inventory", glyph: "◇", projections: ["projects", "tasks", "health"] },
  { id: "workforce", label: "Workforce", glyph: "◎", projections: ["workers", "projects", "health"] },
  { id: "machines", label: "Machines & Transport", glyph: "⬡", projections: ["health", "workers", "projects"] },
  { id: "activity", label: "Activity & Undo", glyph: "↺", projections: ["projects", "tasks", "plan", "health"] },
  { id: "health", label: "System & Health", glyph: "✚", projections: ["health", "workers", "projects"] },
  { id: "settings", label: "Settings", glyph: "⚙", projections: ["health", "ui"] },
];

export const TASK_STATES = [
  { value: "open", label: "Not started" },
  { value: "in_progress", label: "In progress" },
  { value: "blocked", label: "Blocked" },
  { value: "completed", label: "Completed" },
  { value: "cancelled", label: "Dropped" },
];

export const PROJECT_STATES = [
  { value: "active", label: "Active" },
  { value: "proposed", label: "Proposed" },
  { value: "paused", label: "Paused" },
];

export const PRIORITIES = [1, 2, 3, 4];

export function stateLabel(state) {
  return TASK_STATES.find(s => s.value === state)?.label ?? String(state || "Not started");
}

export function normalizePriority(val) {
  if (typeof val === "number" && Number.isInteger(val) && val >= 1 && val <= 4) return val;
  if (typeof val === "string") {
    const m = /^P?([1-4])$/i.exec(val.trim());
    if (m) return Number(m[1]);
  }
  return 3;
}

export function densityMetrics(density) {
  if (density === "compact") return { pad: 8, gap: 4, rowH: 26, text: 12, head: 13 };
  if (density === "spacious") return { pad: 16, gap: 10, rowH: 38, text: 13.5, head: 15 };
  return { pad: 12, gap: 7, rowH: 32, text: 12.5, head: 14 };
}

export function normalizeItems(value) {
  if (Array.isArray(value)) return value;
  if (value && Array.isArray(value.items)) return value.items;
  if (value && Array.isArray(value.rows)) return value.rows;
  if (value && Array.isArray(value.events)) return value.events;
  if (value && Array.isArray(value.blocks)) return value.blocks;
  if (value && Array.isArray(value.conflicts)) return value.conflicts;
  return [];
}

export function paginateSlice(items, page, pageSize) {
  const list = Array.isArray(items) ? items : [];
  const total = list.length;
  const size = Math.max(1, Number(pageSize) || 50);
  const totalPages = Math.max(1, Math.ceil(total / size));
  const safePage = Math.min(Math.max(1, Number(page) || 1), totalPages);
  const start = (safePage - 1) * size;
  const end = Math.min(total, start + size);
  return { items: list.slice(start, end), page: safePage, totalPages, total, start, end };
}

function renderPager(t, idPrefix, pg, onPage, label = "items") {
  if (!pg || pg.totalPages <= 1) return null;
  return h_flex().justify_between().items_center().pt(4).border_t(1).border_color(t.border)
    .child(div().text_size(11).text_color(t.dim).child(
      `Showing ${pg.start + 1}–${pg.end} of ${pg.total} ${label} (Page ${pg.page} of ${pg.totalPages})`
    ))
    .child(h_flex().gap(6)
      .child(pillButton(t, `${idPrefix}-prev`, "← Previous", (_e, cx) => onPage(pg.page - 1, cx), { disabled: pg.page <= 1 }))
      .child(pillButton(t, `${idPrefix}-next`, "Next →", (_e, cx) => onPage(pg.page + 1, cx), { disabled: pg.page >= pg.totalPages })));
}

function formatProgressBar(sent, remaining, complete) {
  const s = typeof sent === "number" && Number.isFinite(sent) ? Math.max(0, sent) : 0;
  const r = typeof remaining === "number" && Number.isFinite(remaining) ? Math.max(0, remaining) : 0;
  const total = s + r;
  const pct = total > 0 ? Math.round((s / total) * 100) : (complete ? 100 : 0);
  const filled = Math.min(10, Math.max(0, Math.round((pct / 100) * 10)));
  const bar = `${"█".repeat(filled)}${"░".repeat(10 - filled)}`;
  return { bar, pct, sent: s, remaining: r, total };
}

export function summarizeTransportProgress(peerStatus) {
  if (!peerStatus || typeof peerStatus !== "object") return null;
  const integrity = peerStatus.integrity && typeof peerStatus.integrity === "object" ? peerStatus.integrity : null;
  const peers = Array.isArray(peerStatus.peers) ? peerStatus.peers : [];
  let totalSent = 0;
  let totalRemaining = 0;
  let activeRoutes = 0;
  let completeRoutes = 0;
  let failedRoutes = 0;
  for (const p of peers) {
    const r = p?.route;
    if (!r || !r.enabled) continue;
    activeRoutes += 1;
    if (typeof r.sent === "number") totalSent += Math.max(0, r.sent);
    if (typeof r.remaining === "number") totalRemaining += Math.max(0, r.remaining);
    if (r.complete === true) completeRoutes += 1;
    if ((typeof r.failures === "number" && r.failures > 0) || Boolean(r.error)) failedRoutes += 1;
  }
  const prog = formatProgressBar(totalSent, totalRemaining, activeRoutes > 0 && completeRoutes === activeRoutes);
  return {
    integrityState: integrity?.state || null,
    integrityChecked: integrity?.checked ?? 0,
    integrityThrough: integrity?.through_sequence ?? null,
    integrityError: integrity?.error || null,
    activeRoutes,
    completeRoutes,
    failedRoutes,
    ...prog,
  };
}

function formatBytes(bytes) {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) return "unknown";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function formatTimestamp(ts) {
  if (!ts) return "never";
  if (typeof ts === "number" && Number.isFinite(ts)) {
    const ms = ts > 1e12 ? ts : ts * 1000;
    try {
      return new Date(ms).toISOString().replace("T", " ").slice(0, 19) + "Z";
    } catch {
      return String(ts);
    }
  }
  return String(ts);
}

function formatLocation(loc) {
  if (!loc) return "Unknown folder";
  if (typeof loc === "string") return loc;
  const bucketMap = {
    inbox: "Inbox",
    known: "Known folder",
    historical: "Historical backfill",
    unknown: "Unknown folder",
  };
  const base = bucketMap[loc.bucket] ?? String(loc.bucket || "Unknown folder");
  const folders = Array.isArray(loc.folders) ? loc.folders.filter(Boolean) : [];
  return folders.length ? `${base} (${folders.join(", ")})` : base;
}

function formatInboxAction(item) {
  const act = item.action ?? item.decision?.action ?? item.proposed_action ?? "none";
  const folder = item.folder ?? item.decision?.folder;
  const readSt = item.read_state ?? item.decision?.read_state;
  const parts = [];
  if (act === "move" && folder) parts.push(`Move → ${folder}`);
  else if (act === "trash") parts.push("Trash");
  else if (act === "keep") parts.push("Keep");
  if (readSt === "read") parts.push("Mark read");
  else if (readSt === "unread") parts.push("Mark unread");
  return parts.length ? parts.join(" · ") : "No mail action";
}

function formatPlanReason(row) {
  if (Array.isArray(row.rationale) && row.rationale.length) return String(row.rationale[0]);
  if (typeof row.reason === "string" && row.reason) return row.reason;
  if (row.local_start && row.local_end) return `${row.local_start} → ${row.local_end}`;
  if (row.window) return String(row.window);
  return String(row.category ?? "");
}

export function formatHumanValue(val) {
  if (val === null || val === undefined) return "none";
  if (typeof val === "boolean") return val ? "yes" : "no";
  if (typeof val === "number" || typeof val === "string") return String(val).replace(/_/g, " ");
  if (Array.isArray(val)) return val.length ? val.map(v => formatHumanValue(v)).join(", ") : "none";
  if (typeof val === "object") {
    const parts = Object.entries(val).map(([k, v]) => `${k}: ${formatHumanValue(v)}`);
    return parts.length ? parts.join(" · ") : "none";
  }
  return String(val);
}

export function statusBadge(t, status, label) {
  const map = {
    connected: { color: t.done, sym: "●", text: label || "LIVE" },
    online: { color: t.done, sym: "●", text: label || "ONLINE" },
    verified: { color: t.done, sym: "✓", text: label || "VERIFIED" },
    local: { color: t.accent, sym: "●", text: label || "LOCAL" },
    connecting: { color: t.working, sym: "◐", text: label || "CONNECTING" },
    disconnected: { color: t.blocked, sym: "○", text: label || "OFFLINE · READ-ONLY" },
    offline: { color: t.ansi1 ?? t.blocked, sym: "○", text: label || "OFFLINE" },
    degraded: { color: t.blocked, sym: "▲", text: label || "DEGRADED" },
    revoked: { color: t.ansi1 ?? t.blocked, sym: "✕", text: label || "REVOKED" },
    error: { color: t.ansi1 ?? t.blocked, sym: "✕", text: label || "AUTH / LINK ERROR" },
    held: { color: t.blocked, sym: "▲", text: label || "HELD" },
    partial: { color: t.blocked, sym: "◆", text: label || "PARTIAL" },
    incomplete: { color: t.blocked, sym: "◆", text: label || "INCOMPLETE" },
    loaded: { color: t.done, sym: "✓", text: label || "LOADED" },
    requested: { color: t.working, sym: "→", text: label || "REQUESTED" },
    failed: { color: t.ansi1 ?? t.blocked, sym: "✕", text: label || "FAILED" },
    started: { color: t.done, sym: "●", text: label || "STARTED" },
    stopped: { color: t.dim, sym: "○", text: label || "STOPPED" },
    frozen: { color: t.accent, sym: "◈", text: label || "FROZEN" },
  };
  const info = map[status] ?? { color: t.muted, sym: "·", text: label || String(status || "UNKNOWN").toUpperCase() };
  return h_flex().px(7).h(20).gap(5).items_center().rounded(5).bg(t.raised).border_1().border_color(t.border)
    .text_size(11).text_color(info.color)
    .child(info.sym)
    .child(info.text);
}

export function pillButton(t, id, label, action, { primary = false, disabled = false, hint = null } = {}) {
  return h_flex().id(id).h(26).px(10).items_center().rounded(6).border_1()
    .border_color(disabled ? t.border : primary ? t.solid : t.input)
    .bg(disabled ? t.surface : primary ? t.solid : t.raised)
    .text_color(disabled ? t.dim : primary ? t.solid_foreground : t.foreground)
    .text_size(11.5).font_medium()
    .when(Boolean(hint), node => node.tooltip(hint))
    .when(!disabled, node => node.cursor_pointer().hover(s => s.bg(primary ? t.accent : t.hover).text_color(primary ? t.accent_foreground : t.foreground))
      .on_mouse_down("left", (_e, cx) => cx.stop_propagation())
      .on_click(action))
    .child(label);
}

function sectionHeader(t, m, title, subtitle = null, right = null) {
  return h_flex().w_full().items_center().justify_between().pb(4).border_b(1).border_color(t.border)
    .child(h_flex().gap(8).items_center()
      .child(div().text_size(m.head).font_semibold().text_color(t.foreground).child(title))
      .when(Boolean(subtitle), el => el.child(div().text_size(11.5).text_color(t.dim).child(subtitle))))
    .when(Boolean(right), el => el.child(right));
}

function capabilityBanner(t, m, title, message, status = "held") {
  return h_flex().p(m.pad).gap(10).items_center().rounded(8).bg(t.surface).border_1().border_color(t.blocked)
    .child(statusBadge(t, status, title))
    .child(div().flex_1().min_w(0).text_size(m.text).text_color(t.foreground).child(message));
}

function hasCapability(snap, extName) {
  const exts = snap?.health?.extensions;
  if (!Array.isArray(exts)) return true;
  return exts.includes(extName);
}

function taskState(rec) {
  return String(rec?.state ?? rec?.data?.state ?? "open");
}

function taskPriority(rec) {
  return normalizePriority(rec?.data?.priority ?? rec?.priority);
}

// ---------------------------------------------------------------------------
// 1. Today
// ---------------------------------------------------------------------------

export function renderTodayView(ctx, t, m) {
  const snap = ctx.snapshot || {};
  const tasks = normalizeItems(snap.tasks);
  const calendar = ctx.calendarRows ?? normalizeItems(snap.calendar);
  const plan = normalizeItems(snap.plan);
  const projects = normalizeItems(snap.projects);
  const focusItems = (Array.isArray(ctx.focusItems) ? ctx.focusItems : []).filter(f => f?.data?.active !== false);
  const readOnly = !ctx.client.isConnected();
  const planNotice = typeof snap.health?.plan === "string" ? snap.health.plan : null;
  const todayFilter = ctx.todayTaskFilter || "active";
  const cap = ctx.planningCapacity || null;

  const activeTasks = tasks.filter(r => {
    const st = taskState(r);
    return st !== "completed" && st !== "cancelled";
  });
  const shownTasks = tasks.filter(r => {
    const st = taskState(r);
    if (todayFilter === "blocked") return st === "blocked";
    if (todayFilter === "due") return Boolean(r?.data?.due) && st !== "completed" && st !== "cancelled";
    if (todayFilter === "all") return true;
    return st !== "completed" && st !== "cancelled";
  });
  const planPg = paginateSlice(plan, ctx.planPage || 1, ctx.planPageSize || 15);
  const taskPg = paginateSlice(shownTasks, ctx.todayTaskPage || 1, ctx.todayTaskPageSize || 20);
  const planPager = renderPager(t, "today-plan-pg", planPg, (p, cx) => { ctx.planPage = p; cx.notify(); }, "plan blocks");
  const taskPager = renderPager(t, "today-task-pg", taskPg, (p, cx) => { ctx.todayTaskPage = p; cx.notify(); }, "tasks");

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Today",
      `${activeTasks.length} active tasks · ${focusItems.length} focused · ${plan.length} plan · ${calendar.length} events · ${projects.length} projects`,
      h_flex().gap(6)
        .when(ctx.selectedIds.size > 0 || ctx.pinnedIds.size > 0, el => el
          .child(pillButton(t, "today-pin", "Pin", (_e, cx) => ctx.pinSelection(cx), { disabled: ctx.selectedIds.size === 0 }))
          .child(pillButton(t, "today-discuss", "Discuss", (_e, cx) => ctx.previewDiscuss("nexus", null, cx), {
            primary: true,
            disabled: readOnly,
            hint: "Preview read-only discussion handoff for selected/pinned records",
          })))
    ))
    .when(Boolean(planNotice), el => el.child(capabilityBanner(t, m, "PLAN HELD", planNotice)))
    .when(Boolean(cap), el => el.child(
      h_flex().px(10).py(6).gap(12).items_center().rounded(7).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(11).font_semibold().text_color(t.accent).child("CAPACITY"))
        .child(div().flex_1().min_w(0).truncate().text_size(11.5).text_color(t.foreground).child(formatHumanValue(cap)))
    ))
    .when(focusItems.length > 0, el => el.child(
      v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.accent)
        .child(div().text_size(11.5).font_semibold().text_color(t.accent).child("PINNED FOCUS"))
        .children(focusItems.slice(0, 6).map((f, i) =>
          h_flex().id(`focus-pin-${f.id ?? i}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
            .child(div().text_size(11).text_color(t.accent).child("■ FOCUS"))
            .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(String(f.data?.title ?? f.data?.task ?? f.id)))
            .child(div().text_size(11).text_color(t.dim).child(String(f.project_id ?? "")))
            .child(pillButton(t, `focus-unpin-${f.id ?? i}`, "Unpin", (_e, cx) => ctx.unpinFocusTask(f, cx), {
              disabled: readOnly,
              hint: "Unpin focus item via focus.save active:false (no deletion)",
            }))
        ))
    ))
    .when(plan.length > 0, el => el.child(
      v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(11.5).font_semibold().text_color(t.accent).child(`PLAN & FOCUS BLOCKS (${plan.length})`))
        .children(planPg.items.map((b, i) => {
          const tag = b.pinned || b.row_type === "focus_block"
            ? "■ FOCUS"
            : b.row_type === "commitment"
              ? "● SCHED"
              : b.category === "waiting"
                ? "▲ WAIT"
                : b.authorization_required
                  ? "◆ DELEG"
                  : "▸ PLAN";
          return h_flex().id(`plan-${planPg.start + i}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
            .child(div().text_size(11).text_color(b.category === "waiting" ? t.blocked : t.accent).child(tag))
            .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(String(b.title ?? b.label ?? "Block")))
            .child(div().text_size(11).text_color(t.dim).truncate().child(formatPlanReason(b)));
        }))
        .when(Boolean(planPager), elP => elP.child(planPager))
    ))
    .child(
      v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
        .child(h_flex().justify_between().items_center()
          .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("PRIORITY TASKS (SELECT WITHOUT MUTATING)"))
          .child(h_flex().gap(4).children([
            { id: "active", label: "Active" },
            { id: "blocked", label: "Blocked" },
            { id: "due", label: "With Due" },
            { id: "all", label: "All" },
          ].map(f => pillButton(t, `today-tf-${f.id}`, f.label, (_e, cx) => {
            ctx.todayTaskFilter = f.id;
            ctx.todayTaskPage = 1;
            cx.notify();
          }, { primary: todayFilter === f.id })))))
        .when(taskPg.items.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No tasks matching current filter.")))
        .children(taskPg.items.map((rec, idx) => renderTaskRow(ctx, t, m, rec, taskPg.start + idx + 1)))
        .when(Boolean(taskPager), elP => elP.child(taskPager))
    )
    .child(
      v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("COMMITMENTS"))
        .when(calendar.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No calendar entries reported.")))
        .children(calendar.slice(0, 10).map((ev, i) =>
          h_flex().id(`today-cal-${i}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
            .child(div().text_size(11).text_color(ev.mirror ? t.dim : ev.conflict ? t.blocked : t.accent)
              .child(ev.mirror ? "◇ MIRROR" : ev.conflict ? "▲ CONFLICT" : `● ${String(ev.availability ?? "busy").toUpperCase()}`))
            .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(String(ev.title ?? ev.summary ?? "Private Busy")))
            .child(div().text_size(11).text_color(t.dim).child(String(ev.local_start ?? ev.start ?? "")))
        ))
    );
}

// ---------------------------------------------------------------------------
// 2. Inbox Review
// ---------------------------------------------------------------------------

export function renderInboxView(ctx, t, m) {
  const snap = ctx.snapshot || {};
  const review = ctx.inboxReview;
  const rawItems = review ? normalizeItems(review) : normalizeItems(snap.inbox);
  const inboxFilter = ctx.inboxFilter || "all";
  const items = rawItems.filter(item => {
    if (inboxFilter === "held") return Boolean(item.has_held_effect || item.status === "held");
    if (inboxFilter === "urgent") return Boolean(item.urgent);
    if (inboxFilter === "unassigned") return !(Array.isArray(item.project_ids) && item.project_ids.length) && !item.project_id;
    return true;
  });
  const projects = normalizeItems(snap.projects);
  const rules = Array.isArray(ctx.inboxRules) ? ctx.inboxRules : [];
  const selectedNums = ctx.selectedInboxNumbers || new Set();
  const selectedRecIds = ctx.selectedInboxRecordIds || new Set();
  const readOnly = !ctx.client.isConnected();
  const inboxNotice = typeof snap.health?.inbox === "string" ? snap.health.inbox : null;
  const inboxEnabled = hasCapability(snap, "inbox");
  const heldCount = rawItems.filter(it => Boolean(it.has_held_effect || it.status === "held")).length;
  const hasReview = Boolean(review?.review_id);
  const hasNums = selectedNums.size > 0;
  const preview = ctx.inboxEffectPreview;
  const pg = review?.pagination || null;
  const curPage = pg?.page ?? 1;
  const totalPages = pg?.total_pages ?? (rawItems.length ? 1 : 0);
  const hasPrev = curPage > 1;
  const hasNext = Boolean(pg?.has_more || (totalPages > 0 && curPage < totalPages));

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Inbox Review",
      `${hasReview ? `Frozen ${review.review_id} · ` : ""}${pg ? `${pg.total} total · ` : ""}${items.length} shown${heldCount ? ` · ${heldCount} held` : ""} · ${selectedNums.size} selected · ${ctx.pinnedIds.size} pinned`,
      h_flex().gap(6)
        .child(pillButton(t, "inbox-open-frozen", hasReview ? "Reload frozen" : "Open frozen inbox", (_e, cx) => ctx.openFrozenInbox(cx), {
          primary: !hasReview,
          disabled: readOnly || !inboxEnabled,
          hint: "Open or resume a frozen Inbox review with stable row numbers (inbox.open)",
        }))
        .child(pillButton(t, "inbox-pin", "Pin selected", (_e, cx) => ctx.pinSelection(cx), {
          disabled: selectedRecIds.size === 0 && ctx.selectedIds.size === 0,
          hint: "Pin selected review_id|row.key records so context stays fixed across views",
        }))
        .child(pillButton(t, "inbox-discuss", "Discuss in Nexus", (_e, cx) => ctx.previewInboxDiscuss(cx), {
          disabled: readOnly || (!hasReview && ctx.pinnedIds.size === 0) || (selectedRecIds.size === 0 && ctx.pinnedIds.size === 0),
          hint: "Preview read-only global Inbox discussion routed exclusively to verified Nexus leader",
        }))
    ))
    .when(!inboxEnabled, el => el.child(
      capabilityBanner(t, m, "CAPABILITY OFF", "Inbox extension is not enabled here. Local project and task work remains available.", "disconnected")
    ))
    .when(Boolean(inboxNotice) && !hasReview, el => el.child(capabilityBanner(t, m, "INBOX HELD", inboxNotice, "held")))
    .when(hasReview, el => el.child(
      v_flex().p(m.pad).gap(8).rounded(8).bg(t.surface).border_1().border_color(t.border)
        .child(h_flex().justify_between().items_center()
          .child(h_flex().gap(8).items_center()
            .child(statusBadge(t, "frozen", `FROZEN SET · REV ${review.vault_revision ?? 0}`))
            .when(review.new_arrivals_count > 0, n => n.child(
              div().text_size(11).text_color(t.accent).child(`+${review.new_arrivals_count} new arrival(s) waiting for next set`)
            )))
          .child(div().text_size(11).text_color(t.dim).child(
            hasNums ? `Selected numbers: ${[...selectedNums].map(n => `#${n}`).join(", ")}` : "Click rows or numbers below to stage bulk decisions"
          )))
        .child(h_flex().gap(6).flex_wrap().items_center()
          .child(pillButton(t, "inbox-bulk-read", "Mark Read", (_e, cx) => ctx.applyInboxDecision({ read_state: "read" }, cx), {
            disabled: readOnly || !hasNums,
            hint: "Stage bulk mark-read decision on selected row numbers (inbox.decide)",
          }))
          .child(pillButton(t, "inbox-bulk-unread", "Mark Unread", (_e, cx) => ctx.applyInboxDecision({ read_state: "unread" }, cx), {
            disabled: readOnly || !hasNums,
            hint: "Stage bulk mark-unread decision on selected row numbers (inbox.decide)",
          }))
          .child(pillButton(t, "inbox-bulk-keep", "Keep", (_e, cx) => ctx.applyInboxDecision({ action: "keep" }, cx), {
            disabled: readOnly || !hasNums,
            hint: "Stage bulk keep decision on selected row numbers (inbox.decide)",
          }))
          .child(pillButton(t, "inbox-bulk-trash", "Trash", (_e, cx) => ctx.applyInboxDecision({ action: "trash" }, cx), {
            disabled: readOnly || !hasNums,
            hint: "Stage bulk trash decision on selected row numbers (inbox.decide)",
          }))
          .child(pillButton(t, "inbox-bulk-assoc", "Associate Project", (_e, cx) => ctx.applyInboxDecision({ add_projects: [ctx.inboxTargetProjectId] }, cx), {
            disabled: readOnly || !hasNums || !ctx.inboxTargetProjectId,
            hint: ctx.inboxTargetProjectId ? "Additively associate selected rows to chosen project (inbox.decide)" : "Choose a target project chip below first",
          }))
          .child(pillButton(t, "inbox-preview-fx", "Preview Effects", (_e, cx) => ctx.previewInboxEffects(cx), {
            primary: true,
            disabled: readOnly,
            hint: "Preview planned provider effects via inbox.preview (owner approval required externally)",
          }))
          .when(hasNums, n => n.child(pillButton(t, "inbox-clear-sel", "Clear selection", (_e, cx) => ctx.clearInboxSelection(cx)))))
        .when(Boolean(ctx.inboxFolderInput), elMove => elMove.child(
          h_flex().gap(6).items_center()
            .child(div().text_size(11).text_color(t.dim).child("Move folder:"))
            .child(Input.new(ctx.inboxFolderInput).h(26).w(180).px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(11.5).text_color(t.foreground))
            .child(pillButton(t, "inbox-bulk-move", "Move to Folder", (_e, cx) => ctx.moveInboxToFolder(cx), {
              disabled: readOnly || !hasNums || !String(ctx.inboxMoveFolder || "").trim(),
              hint: "Stage bulk move decision to specified folder (inbox.decide)",
            }))
            .child(div().flex_1())
            .children(["all", "held", "urgent", "unassigned"].map(f =>
              pillButton(t, `inbox-flt-${f}`, f[0].toUpperCase() + f.slice(1), (_e, cx) => {
                ctx.inboxFilter = f;
                cx.notify();
              }, { primary: inboxFilter === f })
            ))
        ))
        .when(Boolean(pg) && totalPages > 0, elPg => elPg.child(
          h_flex().justify_between().items_center().pt(4).border_t(1).border_color(t.border)
            .child(div().text_size(11).text_color(t.dim).child(
              `Page ${curPage} of ${totalPages} (${pg.total} frozen rows; selection preserved across pages)`
            ))
            .child(h_flex().gap(6)
              .child(pillButton(t, "inbox-page-prev", "← Previous", (_e, cx) => ctx.goInboxPage(curPage - 1, cx), {
                disabled: readOnly || !hasPrev,
                hint: "Previous page of frozen Inbox review",
              }))
              .child(pillButton(t, "inbox-page-next", "Next →", (_e, cx) => ctx.goInboxPage(curPage + 1, cx), {
                disabled: readOnly || !hasNext,
                hint: "Next page of frozen Inbox review",
              })))
        ))
        .when(projects.length > 0, el2 => el2.child(
          h_flex().gap(5).flex_wrap().items_center()
            .child(div().text_size(11).text_color(t.dim).child("Associate target:"))
            .children(projects.slice(0, 8).map(p => {
              const pid = String(p.id ?? p.project_id ?? "");
              const label = String(p.data?.title ?? p.data?.name ?? pid);
              return pillButton(t, `inbox-proj-${pid}`, label, (_e, cx) => ctx.setInboxTargetProject(pid, cx), {
                primary: ctx.inboxTargetProjectId === pid,
              });
            }))
        ))
    ))
    .when(Boolean(preview), el => el.child(
      v_flex().p(m.pad).gap(6).rounded(8).bg(t.surface).border_1().border_color(t.blocked)
        .child(h_flex().justify_between().items_center()
          .child(statusBadge(t, "held", "OWNER CONTROL REQUIRED · PREVIEW ONLY"))
          .child(pillButton(t, "inbox-prev-close", "Dismiss", (_e, cx) => ctx.clearInboxPreview(cx))))
        .child(div().text_size(11.5).text_color(t.blocked).child(
          "Preview bound to exact rows and revisions. Not approved, not executed, and not verified. Use the local owner CLI to approve."
        ))
        .child(div().text_size(11.5).text_color(t.foreground).child(
          `Review ${preview.review_id} · ${preview.row_count} row(s) [${(preview.numbers || []).map(n => `#${n}`).join(", ")}] · ${preview.effect_count} planned effect(s) · digest ${String(preview.preview_digest || "").slice(0, 16)}`
        ))
        .children((preview.effects || []).slice(0, 8).map((fx, i) =>
          h_flex().id(`inbox-fx-${i}`).px(8).py(4).gap(8).rounded(5).bg(t.raised)
            .child(div().text_size(11).font_semibold().text_color(t.accent).child(String(fx.effect_kind ?? "effect").toUpperCase()))
            .child(div().flex_1().min_w(0).truncate().text_size(11.5).text_color(t.foreground).child(
              `${fx.source ?? ""} · ${formatHumanValue(fx.target ?? fx.row_key ?? "")}${fx.folder ? ` → ${fx.folder}` : ""}`
            ))
        ))
    ))
    .when(rules.length > 0, el => el.child(
      v_flex().p(8).gap(4).rounded(7).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(11).font_semibold().text_color(t.dim).child(`INBOX RULES (${rules.length} read-only)`))
        .children(rules.slice(0, 4).map((r, i) =>
          div().id(`inbox-rule-${i}`).text_size(11).text_color(t.muted).truncate()
            .child(`${r.name ?? r.id ?? `rule-${i + 1}`} · ${formatHumanValue(r.action ?? r.status ?? "active")}`)
        ))
    ))
    .when(items.length === 0 && inboxEnabled && !inboxNotice, el => el.child(
      div().p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border).text_size(m.text).text_color(t.dim)
        .child(hasReview ? "No frozen rows match this filter." : "No inbox items loaded. Click Open frozen inbox to freeze a review set from local Vault records.")
    ))
    .children(items.slice(0, Math.max(ctx.inboxPageSize || 50, 50)).map((item, idx) => {
      const rowKey = String(item.key ?? item.id ?? `inbox-${idx + 1}`);
      const recordId = hasReview && item.key ? `${review.review_id}|${item.key}` : rowKey;
      const rowNumStr = String(item.number ?? (idx + 1));
      const selected = selectedNums.has(rowNumStr) || selectedRecIds.has(recordId) || ctx.selectedIds.has(recordId);
      const pinned = ctx.pinnedIds.has(recordId);
      const held = Boolean(item.has_held_effect || item.status === "held");
      const incomplete = Boolean(item.incomplete);
      const isBackfill = Boolean(item.history || item.backfill || item.location?.bucket === "historical");
      const locationText = formatLocation(item.location);
      const projText = Array.isArray(item.project_ids) && item.project_ids.length
        ? item.project_ids.join(", ")
        : (item.project_id ?? "unassigned");
      const accountText = item.account || item.label || item.source || "account unknown";
      const lateCount = Array.isArray(item.late_suggestions) ? item.late_suggestions.length : 0;
      const actionText = formatInboxAction(item);

      return v_flex().id(`inbox-row-${rowKey}`).px(10).py(7).gap(4).rounded(7)
        .bg(selected ? t.selected : t.surface)
        .border_1().border_color(held ? t.blocked : selected ? t.accent : t.border)
        .cursor_pointer().hover(s => s.bg(selected ? t.selected : t.hover))
        .on_click((_e, cx) => ctx.toggleInboxRow(recordId, rowNumStr, cx))
        .child(h_flex().gap(8).items_center()
          .child(div().w(28).text_size(11).font_semibold().text_color(selected ? t.accent : t.dim).child(`#${rowNumStr}`))
          .child(div().flex_1().min_w(0).truncate().text_size(m.text).font_medium().text_color(t.foreground)
            .child(String(item.title ?? item.subject ?? rowKey)))
          .when(Boolean(item.urgent), el => el.child(statusBadge(t, "error", "URGENT")))
          .when(held, el => el.child(statusBadge(t, "held", "HELD")))
          .when(incomplete, el => el.child(statusBadge(t, "incomplete", "INCOMPLETE")))
          .when(pinned, el => el.child(div().px(5).rounded(4).bg(t.raised).text_size(10).text_color(t.accent).child("PINNED")))
          .child(div().text_size(11).text_color(t.muted).child(actionText)))
        .child(div().pl(36).text_size(11).text_color(t.dim).truncate().child(
          `${isBackfill ? "BACKFILL" : "INBOX"} · ${accountText} · ${locationText} · project: ${projText}${item.sender ? ` · from: ${item.sender}` : ""}${lateCount ? ` · +${lateCount} late suggestion(s)` : ""}`
        ))
        .when(Boolean(item.detail), el => el.child(
          div().pl(36).text_size(11).text_color(held ? t.blocked : t.muted).truncate().child(String(item.detail))
        ));
    }));
}

// ---------------------------------------------------------------------------
// 3. Calendar
// ---------------------------------------------------------------------------

export function renderCalendarView(ctx, t, m) {
  const snap = ctx.snapshot || {};
  const events = ctx.calendarRows ?? normalizeItems(snap.calendar);
  const sources = Array.isArray(ctx.calendarSources) ? ctx.calendarSources : [];
  const enabledSources = ctx.enabledCalendarSources;
  const calNotice = typeof snap.health?.calendar === "string" ? snap.health.calendar : null;
  const calEnabled = hasCapability(snap, "calendar");
  const readOnly = !ctx.client.isConnected();
  const conflictCount = events.filter(ev => Boolean(ev.conflict)).length;
  const calViewMode = ctx.calViewMode || "day";
  const calDate = ctx.calDate || "";
  const freshness = ctx.calendarFreshness || null;
  const calConflicts = normalizeItems(ctx.calendarConflicts);
  const calPg = paginateSlice(events, ctx.calPage || 1, ctx.calPageSize || 50);
  const calPager = renderPager(t, "cal-ev-pg", calPg, (p, cx) => { ctx.calPage = p; cx.notify(); }, "events");

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Calendar",
      `${calDate ? `${calDate} · ` : ""}${calViewMode} · ${events.length} occurrences${conflictCount ? ` · ${conflictCount} conflicts` : ""} · mirrors ${ctx.calHideMirrors ? "hidden" : "shown"}`,
      h_flex().gap(6)
        .child(pillButton(t, "cal-day-mode", "Day", (_e, cx) => ctx.setCalendarMode("day", cx), {
          primary: calViewMode === "day",
          disabled: readOnly || !calEnabled,
        }))
        .child(pillButton(t, "cal-week-mode", "Week", (_e, cx) => ctx.setCalendarMode("week", cx), {
          primary: calViewMode === "week",
          disabled: readOnly || !calEnabled,
        }))
        .child(pillButton(t, "cal-prev-date", "←", (_e, cx) => ctx.shiftCalendarDate(-1, cx), {
          disabled: readOnly || !calEnabled,
          hint: calViewMode === "week" ? "Previous week" : "Previous day",
        }))
        .child(pillButton(t, "cal-today-date", "Today", (_e, cx) => ctx.resetCalendarDate(cx), {
          disabled: readOnly || !calEnabled,
        }))
        .child(pillButton(t, "cal-next-date", "→", (_e, cx) => ctx.shiftCalendarDate(1, cx), {
          disabled: readOnly || !calEnabled,
          hint: calViewMode === "week" ? "Next week" : "Next day",
        }))
        .child(pillButton(t, "cal-toggle-mirrors", ctx.calHideMirrors ? "Mirrors: Hidden" : "Mirrors: Shown", (_e, cx) => ctx.toggleCalendarOption("hide_mirrors", cx), {
          primary: !ctx.calHideMirrors,
          disabled: readOnly || !calEnabled,
          hint: "Toggle hide_mirrors in calendar.list without double-counting availability",
        }))
        .child(pillButton(t, "cal-toggle-hidden", ctx.calIncludeHidden ? "Hidden Cals: On" : "Hidden Cals: Off", (_e, cx) => ctx.toggleCalendarOption("include_hidden", cx), {
          primary: Boolean(ctx.calIncludeHidden),
          disabled: readOnly || !calEnabled,
          hint: "Include hidden source calendars in display overlay (calendar.list)",
        }))
        .child(pillButton(t, "cal-reload", "Reload", (_e, cx) => ctx.loadCalendarView(cx), { disabled: readOnly || !calEnabled }))
    ))
    .when(!calEnabled, el => el.child(
      capabilityBanner(t, m, "CAPABILITY OFF", "Calendar extension is not enabled here.", "disconnected")
    ))
    .when(Boolean(calNotice) && !ctx.calendarRows, el => el.child(capabilityBanner(t, m, "CALENDAR HELD", calNotice, "held")))
    .when(Boolean(freshness?.stale_count > 0 || freshness?.status === "stale"), el => el.child(
      capabilityBanner(t, m, "STALE CALENDAR", `Freshness check: ${formatHumanValue(freshness)}`, "held")
    ))
    .when(calConflicts.length > 0, el => el.child(
      v_flex().p(8).gap(4).rounded(7).bg(t.surface).border_1().border_color(t.blocked)
        .child(div().text_size(11).font_semibold().text_color(t.blocked).child(`CALENDAR CONFLICTS (${calConflicts.length})`))
        .children(calConflicts.slice(0, 4).map((c, i) =>
          div().id(`cal-conf-${i}`).text_size(11).text_color(t.foreground).truncate().child(formatHumanValue(c))
        ))
    ))
    .when(sources.length > 0, el => el.child(
      h_flex().gap(6).flex_wrap().p(8).rounded(7).bg(t.surface).border_1().border_color(t.border).items_center()
        .child(div().text_size(11).text_color(t.dim).child("Overlays:"))
        .children(sources.map(src => {
          const sid = String(src.source_id ?? src.id ?? "");
          const active = !enabledSources || enabledSources.has(sid);
          const lbl = `${src.label ?? sid}${src.stale ? " (stale)" : src.hidden ? " (hidden)" : ""}`;
          return pillButton(t, `cal-src-${sid}`, lbl, (_e, cx) => ctx.toggleCalendarSource(sid, cx), {
            primary: active,
            disabled: readOnly,
          });
        }))
    ))
    .when(events.length === 0 && calEnabled && !calNotice, el => el.child(
      div().p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border).text_size(m.text).text_color(t.dim)
        .child("No calendar occurrences in current view.")
    ))
    .children(calPg.items.map((ev, idx) => {
      const avail = String(ev.availability ?? "busy").toUpperCase();
      const stale = Boolean(ev.stale);
      const mirror = Boolean(ev.mirror);
      const conflict = Boolean(ev.conflict);
      const cancelled = ev.status === "cancelled";
      const sourceText = ev.source_label ?? ev.source_id ?? ev.source ?? "unknown source";
      const startText = ev.local_start ?? ev.start ?? "?";
      const endText = ev.local_end ?? ev.end ?? "?";
      const tzText = ev.timezone ?? ev.tz ?? "UTC";
      const conflictText = conflict && Array.isArray(ev.conflict_types) && ev.conflict_types.length
        ? ` · conflict: ${ev.conflict_types.join(", ").replace(/_/g, " ")}`
        : "";
      const extras = [];
      if (ev.all_day || ev.allDay) extras.push("all day");
      if (ev.hidden_source) extras.push("hidden calendar");
      if (ev.prep_minutes > 0) extras.push(`prep ${ev.prep_minutes}m`);
      if (ev.travel_minutes > 0) extras.push(`travel ${ev.travel_minutes}m`);
      const extraText = extras.length ? ` · ${extras.join(" · ")}` : "";

      const badgeLabel = cancelled
        ? "✕ CANCELLED"
        : mirror
          ? "◇ MIRROR"
          : conflict
            ? "▲ CONFLICT"
            : stale
              ? "▲ STALE"
              : `● ${avail}`;
      const badgeColor = cancelled
        ? (t.ansi1 ?? t.blocked)
        : mirror
          ? t.dim
          : (conflict || stale)
            ? t.blocked
            : t.accent;

      return h_flex().id(`cal-row-${ev.row_id ?? ev.event_key ?? idx}`).min_h(m.rowH + 6).px(10).py(6).gap(10).items_center().rounded(7)
        .bg(t.surface).border_1().border_color(conflict || stale ? t.blocked : t.border)
        .child(div().w(88).text_size(11).font_semibold().text_color(badgeColor).child(badgeLabel))
        .child(v_flex().flex_1().min_w(0).gap(2)
          .child(div().text_size(m.text).font_medium().truncate().text_color(t.foreground).child(String(ev.title ?? ev.summary ?? "Private Busy")))
          .child(div().text_size(11).text_color(t.dim).truncate().child(
            `${sourceText} · ${startText} → ${endText} (${tzText})${extraText}${conflictText}`
          )));
    }))
    .when(Boolean(calPager), elP => elP.child(calPager));
}

// ---------------------------------------------------------------------------
// 4. Projects & Tasks
// ---------------------------------------------------------------------------

function renderTaskRow(ctx, t, m, rec, rowNum) {
  const id = String(rec.id ?? `task-${rowNum}`);
  const title = String(rec?.data?.title ?? rec?.title ?? id);
  const priority = taskPriority(rec);
  const state = taskState(rec);
  const due = rec?.data?.due ? String(rec.data.due) : null;
  const blockerNote = rec?.data?.blocker_note ? String(rec.data.blocker_note) : null;
  const unmetCount = Array.isArray(rec?.unmet) ? rec.unmet.length : (Array.isArray(rec?.data?.blocked_by) ? rec.data.blocked_by.length : 0);
  const isClosed = state === "completed" || state === "cancelled";
  const selected = ctx.selectedIds.has(id);
  const editing = ctx.editingTaskId === id;
  const readOnly = !ctx.client.isConnected();
  const tone = state === "blocked" ? t.blocked : state === "completed" ? t.done : state === "in_progress" ? t.working : t.muted;
  const sym = state === "blocked" ? "▲" : state === "completed" ? "✓" : state === "in_progress" ? "●" : state === "cancelled" ? "✕" : "○";

  return v_flex().id(`task-wrap-${id}`).gap(6)
    .child(v_flex().id(`task-row-${id}`).px(10).py(6).gap(3).rounded(7)
      .bg(selected ? t.selected : t.raised).border_1().border_color(state === "blocked" ? t.blocked : selected ? t.accent : t.border)
      .cursor_pointer().hover(s => s.bg(selected ? t.selected : t.hover))
      .on_click((_e, cx) => ctx.toggleSelect(id, rowNum, cx))
      .child(h_flex().gap(6).items_center()
        .child(div().w(24).text_size(11).text_color(t.dim).child(`#${rowNum}`))
        .child(div().px(5).rounded(4).bg(t.surface).text_size(11).font_semibold().text_color(t.accent).child(`P${priority}`))
        .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(title))
        .when(Boolean(due), el => el.child(div().px(5).rounded(4).bg(t.surface).text_size(10.5).text_color(t.muted).child(`due ${due}`)))
        .child(div().text_size(11).text_color(tone).child(`${sym} ${stateLabel(state)}`))
        .when(state === "open", el => el.child(pillButton(t, `task-start-${id}`, "Start", (_e, cx) => {
          cx.stop_propagation();
          ctx.quickTaskState(rec, "in_progress", cx);
        }, { disabled: readOnly, hint: "Move task to In progress (task.save)" })))
        .when(state === "in_progress", el => el.child(pillButton(t, `task-done-${id}`, "Complete", (_e, cx) => {
          cx.stop_propagation();
          ctx.quickTaskState(rec, "completed", cx);
        }, { disabled: readOnly, hint: "Mark task Completed (task.save; enforces unmet prerequisites/signoff)" })))
        .when(isClosed, el => el.child(pillButton(t, `task-reopen-${id}`, "Reopen", (_e, cx) => {
          cx.stop_propagation();
          ctx.reopenTask(rec, cx);
        }, { disabled: readOnly, hint: "Reopen task to Not started (task.save)" })))
        .when(!isClosed, el => el.child(pillButton(t, `task-focus-${id}`, "Focus", (_e, cx) => {
          cx.stop_propagation();
          ctx.pinFocusTask(rec, cx);
        }, { disabled: readOnly, hint: "Pin task to Today focus (focus.save)" })))
        .child(pillButton(t, `task-hist-${id}`, "History", (_e, cx) => {
          cx.stop_propagation();
          ctx.inspectRecordHistory(rec.project_id, "task", rec.id, cx);
        }, { disabled: readOnly, hint: "Inspect revision history & undo preview" }))
        .child(pillButton(t, `task-edit-${id}`, editing ? "Close" : "Edit", (_e, cx) => {
          cx.stop_propagation();
          ctx.toggleEditTask(rec, cx);
        })))
      .when(Boolean(blockerNote) || unmetCount > 0, el => el.child(
        div().pl(32).text_size(11).text_color(t.blocked).truncate().child(
          `${unmetCount > 0 ? `▲ Blocked by ${unmetCount} prerequisite(s)` : "▲ Blocker"}${blockerNote ? ` · ${blockerNote}` : ""}`
        )
      )))
    .when(editing, el => el.child(renderTaskEditor(ctx, t, m, rec)));
}

function renderTaskEditor(ctx, t, m, rec) {
  const readOnly = !ctx.client.isConnected();
  const siblingTasks = normalizeItems(ctx.snapshot?.tasks).filter(r => r.project_id === rec.project_id && r.id !== rec.id);
  const blockedBy = new Set(Array.isArray(ctx.taskDraft.blocked_by) ? ctx.taskDraft.blocked_by : []);

  return v_flex().id(`task-editor-${rec.id}`).p(m.pad).gap(8).rounded(7).bg(t.surface).border_1().border_color(t.accent)
    .child(h_flex().justify_between().items_center()
      .child(div().text_size(11.5).font_semibold().text_color(t.accent).child(`Edit task ${rec.id} · rev ${String(rec.revision ?? "new").slice(0, 12)}`))
      .when(readOnly, el => el.child(statusBadge(t, "disconnected", "READ-ONLY OFFLINE"))))
    .child(Input.new(ctx.taskTitleInput).h(32).px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(m.text).text_color(t.foreground))
    .child(h_flex().gap(8).items_center()
      .child(div().text_size(11).text_color(t.dim).child("Due (YYYY-MM-DD):"))
      .child(Input.new(ctx.taskDueInput).h(28).w(150).px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(11.5).text_color(t.foreground))
      .child(div().text_size(11).text_color(t.dim).child("Blocker note:"))
      .child(Input.new(ctx.taskBlockerInput).h(28).flex_1().px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(11.5).text_color(t.foreground)))
    .child(h_flex().gap(6).items_center()
      .child(div().text_size(11).text_color(t.dim).child("Priority:"))
      .children(PRIORITIES.map(p =>
        pillButton(t, `prio-${rec.id}-${p}`, `P${p}`, (_e, cx) => ctx.setDraftField("priority", p, cx), { primary: ctx.taskDraft.priority === p })
      )))
    .child(h_flex().gap(6).flex_wrap().items_center()
      .child(div().text_size(11).text_color(t.dim).child("State:"))
      .children(TASK_STATES.map(st =>
        pillButton(t, `state-${rec.id}-${st.value}`, st.label, (_e, cx) => ctx.setDraftField("state", st.value, cx), { primary: ctx.taskDraft.state === st.value })
      )))
    .when(siblingTasks.length > 0, el => el.child(
      h_flex().gap(5).flex_wrap().items_center()
        .child(div().text_size(11).text_color(t.dim).child("Blocked by:"))
        .children(siblingTasks.slice(0, 6).map(other => {
          const active = blockedBy.has(other.id);
          return pillButton(t, `dep-${rec.id}-${other.id}`, String(other.data?.title ?? other.id), (_e, cx) => ctx.toggleDraftBlocker(other.id, cx), { primary: active });
        }))
    ))
    .child(h_flex().gap(8).justify_end()
      .when(Boolean(ctx.pendingMutationReqId), el => el.child(
        pillButton(t, `recover-${rec.id}`, "Check outcome", (_e, cx) => ctx.recoverPendingOutcome(cx), { disabled: readOnly, hint: "Look up previous request_id without replaying mutation" })
      ))
      .child(pillButton(t, `save-${rec.id}`, "Save task", (_e, cx) => ctx.saveEditedTask(rec, cx), {
        primary: true,
        disabled: readOnly || ctx.savingTask,
        hint: readOnly ? "Reconnect to local runtime to save changes" : "Commit typed task.save with expected revision and request_id",
      })));
}

export function renderProjectsView(ctx, t, m) {
  const snap = ctx.snapshot || {};
  const projects = normalizeItems(snap.projects);
  const allTasks = normalizeItems(snap.tasks);
  const projFilter = ctx.projectTaskFilter || "all";
  const taskQuery = String(ctx.projectTaskQuery || "").trim().toLowerCase();
  const readOnly = !ctx.client.isConnected();
  const filteredTasks = allTasks.filter(r => {
    if (ctx.selectedProjectId && r.project_id !== ctx.selectedProjectId) return false;
    const st = taskState(r);
    if (projFilter === "active" && (st === "completed" || st === "cancelled")) return false;
    if (projFilter === "blocked" && st !== "blocked") return false;
    if (projFilter === "completed" && st !== "completed" && st !== "cancelled") return false;
    if (taskQuery) {
      const hay = `${r.id ?? ""} ${r.data?.title ?? ""} ${r.data?.blocker_note ?? ""}`.toLowerCase();
      if (!hay.includes(taskQuery)) return false;
    }
    return true;
  });
  const taskPg = paginateSlice(filteredTasks, ctx.tasksPage || 1, ctx.tasksPageSize || 50);
  const taskPagerTop = renderPager(t, "proj-task-pg-top", taskPg, (p, cx) => { ctx.tasksPage = p; cx.notify(); }, "tasks");
  const taskPagerBot = renderPager(t, "proj-task-pg-bot", taskPg, (p, cx) => { ctx.tasksPage = p; cx.notify(); }, "tasks");
  const showAllProjs = Boolean(ctx.showAllProjectChips);
  const visibleProjects = showAllProjs ? projects : projects.slice(0, 24);

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Projects & Tasks",
      `${projects.length} projects · ${filteredTasks.length} matching (${allTasks.length} total tasks)`,
      h_flex().gap(6)
        .when(Boolean(ctx.selectedProjectId), el => el
          .child(pillButton(t, "proj-open-comp", "Companion", (_e, cx) => ctx.openCompanionFor(ctx.selectedProjectId, cx)))
          .child(pillButton(t, "proj-clear", "All projects", (_e, cx) => ctx.selectProject(null, cx))))
        .when(ctx.selectedIds.size > 0 || ctx.pinnedIds.size > 0, el => el.child(
          pillButton(t, "proj-discuss", "Discuss", (_e, cx) => ctx.previewDiscuss(ctx.selectedProjectId ? "project" : "nexus", ctx.selectedProjectId, cx), {
            disabled: readOnly,
            hint: ctx.selectedProjectId ? "Preview project-scoped discussion handoff" : "Preview Nexus discussion handoff",
          })
        ))
        .child(pillButton(t, "proj-new-project", ctx.creatingProject ? "Cancel project" : "+ New project", (_e, cx) => ctx.toggleNewProject(cx), {
          disabled: readOnly,
          hint: "Create a new local MAVEN project (project.save)",
        }))
        .child(pillButton(t, "proj-new-task", "+ New draft", (_e, cx) => ctx.startNewTask(cx), {
          disabled: !ctx.selectedProjectId,
          hint: ctx.selectedProjectId ? "Draft a new task in selected project" : "Select a project first",
        }))
    ))
    .when(ctx.creatingProject && Boolean(ctx.projectTitleInput), el => el.child(
      v_flex().p(m.pad).gap(8).rounded(7).bg(t.surface).border_1().border_color(t.accent)
        .child(div().text_size(11.5).font_semibold().text_color(t.accent).child("NEW PROJECT (LOCAL FIRST)"))
        .child(h_flex().gap(8).items_center()
          .child(div().text_size(11).text_color(t.dim).child("Title:"))
          .child(Input.new(ctx.projectTitleInput).h(28).flex_1().px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(m.text).text_color(t.foreground))
          .children(PROJECT_STATES.map(st =>
            pillButton(t, `new-pstate-${st.value}`, st.label, (_e, cx) => {
              ctx.projectDraft.state = st.value;
              cx.notify();
            }, { primary: (ctx.projectDraft?.state || "active") === st.value })
          ))
          .child(pillButton(t, "proj-create-save", "Create project", (_e, cx) => ctx.createProject(cx), {
            primary: true,
            disabled: readOnly || !String(ctx.projectDraft?.title || "").trim(),
          })))
    ))
    .child(h_flex().gap(6).flex_wrap().items_center()
      .when(projects.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No projects in snapshot.")))
      .children(visibleProjects.map(p => {
        const pid = String(p.id ?? p.project_id ?? "");
        const label = String(p.data?.title ?? p.data?.name ?? p.name ?? pid);
        const folderless = !p.data?.workspace && !p.workspace;
        const active = ctx.selectedProjectId === pid;
        return pillButton(t, `proj-chip-${pid}`, folderless ? `${label} (knowledge-only)` : label, (_e, cx) => ctx.selectProject(pid, cx), { primary: active });
      }))
      .when(projects.length > 24, el => el.child(
        pillButton(t, "proj-chips-more", showAllProjs ? "Show fewer" : `+${projects.length - 24} more`, (_e, cx) => {
          ctx.showAllProjectChips = !ctx.showAllProjectChips;
          cx.notify();
        })
      )))
    .child(h_flex().gap(6).flex_wrap().items_center()
      .child(div().text_size(11).text_color(t.dim).child("Show:"))
      .children([
        { id: "all", label: "All" },
        { id: "active", label: "Active" },
        { id: "blocked", label: "Blocked" },
        { id: "completed", label: "Closed" },
      ].map(f => pillButton(t, `proj-tf-${f.id}`, f.label, (_e, cx) => {
        ctx.projectTaskFilter = f.id;
        ctx.tasksPage = 1;
        cx.notify();
      }, { primary: projFilter === f.id })))
      .when(Boolean(ctx.projectTaskQueryInput), elQ => elQ
        .child(div().text_size(11).text_color(t.dim).child("Filter:"))
        .child(Input.new(ctx.projectTaskQueryInput).h(26).w(200).px(8).rounded(6).border_1().border_color(t.input).bg(t.surface).text_size(11.5).text_color(t.foreground))
        .when(Boolean(taskQuery), elC => elC.child(pillButton(t, "proj-q-clear", "Clear", (_e, cx) => ctx.clearProjectTaskQuery(cx))))))
    .when(ctx.creatingTask && Boolean(ctx.selectedProjectId), el => el.child(
      renderTaskEditor(ctx, t, m, { id: ctx.taskDraft.id || "new-task", project_id: ctx.selectedProjectId, revision: null, data: ctx.taskDraft })
    ))
    .when(Boolean(taskPagerTop), elP => elP.child(taskPagerTop))
    .child(v_flex().gap(m.gap)
      .when(taskPg.items.length === 0, el => el.child(div().p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border).text_size(m.text).text_color(t.dim).child("No tasks for this filter.")))
      .children(taskPg.items.map((rec, idx) => renderTaskRow(ctx, t, m, rec, taskPg.start + idx + 1))))
    .when(Boolean(taskPagerBot), elP => elP.child(taskPagerBot));
}

// ---------------------------------------------------------------------------
// 5. Knowledge & Inventory
// ---------------------------------------------------------------------------

export function renderKnowledgeView(ctx, t, m) {
  const snap = ctx.snapshot || {};
  const projects = normalizeItems(snap.projects);
  const readOnly = !ctx.client.isConnected();
  const invGlobal = ctx.inventoryGlobal || null;
  const invHealth = ctx.inventoryHealth || null;
  const invProject = ctx.inventoryProjectView || null;
  const invConflicts = normalizeItems(ctx.inventoryConflicts);
  const knowledgeItems = Array.isArray(ctx.knowledgeResults) ? ctx.knowledgeResults : [];
  const workspaces = Array.isArray(ctx.workspaceBindings) ? ctx.workspaceBindings : [];
  const invAssets = Array.isArray(invProject?.assets) ? invProject.assets : [];
  const invPg = paginateSlice(invAssets, ctx.invPage || 1, 25);
  const invPager = renderPager(t, "know-inv-pg", invPg, (p, cx) => { ctx.invPage = p; cx.notify(); }, "assets");
  const knowPg = paginateSlice(knowledgeItems, ctx.knowPage || 1, 25);
  const knowPager = renderPager(t, "know-rec-pg", knowPg, (p, cx) => { ctx.knowPage = p; cx.notify(); }, "records");
  const healthCats = invHealth?.categories && typeof invHealth.categories === "object"
    ? Object.entries(invHealth.categories).filter(([, list]) => Array.isArray(list) && list.length > 0)
    : [];

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Knowledge & Inventory",
      "Local-first index · asset protection · explicit provenance",
      h_flex().gap(6)
        .child(pillButton(t, "know-new-toggle", ctx.creatingKnowledge ? "Cancel note" : "+ Propose knowledge", (_e, cx) => ctx.toggleNewKnowledge(cx), {
          disabled: readOnly || !ctx.selectedProjectId,
          hint: ctx.selectedProjectId ? "Save proposed knowledge record in selected project (knowledge.save)" : "Select a project below first",
        }))
        .child(pillButton(t, "know-reload", "Refresh inventory", (_e, cx) => ctx.loadKnowledgeAndInventory(cx), {
          disabled: readOnly,
        }))
    ))
    .when(Boolean(ctx.knowledgeQueryInput), el => el.child(
      h_flex().gap(6).items_center()
        .child(Input.new(ctx.knowledgeQueryInput).h(30).flex_1().px(8).rounded(6).border_1().border_color(t.input).bg(t.surface).text_size(m.text).text_color(t.foreground))
        .child(pillButton(t, "know-search-btn", "Search", (_e, cx) => ctx.runKnowledgeSearch(cx), {
          primary: true,
          disabled: readOnly,
        }))
        .when(Boolean(ctx.knowledgeQuery), el2 => el2.child(
          pillButton(t, "know-search-clear", "Clear", (_e, cx) => ctx.clearKnowledgeSearch(cx))
        ))
    ))
    .when(ctx.creatingKnowledge && Boolean(ctx.selectedProjectId) && Boolean(ctx.knowledgeTitleInput) && Boolean(ctx.knowledgeBodyInput), el => el.child(
      v_flex().p(m.pad).gap(8).rounded(8).bg(t.surface).border_1().border_color(t.accent)
        .child(div().text_size(11.5).font_semibold().text_color(t.accent).child(`PROPOSE KNOWLEDGE · ${ctx.selectedProjectId} (status=proposed; owner accepts separately)`))
        .child(Input.new(ctx.knowledgeTitleInput).h(28).px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(m.text).text_color(t.foreground))
        .child(Input.new(ctx.knowledgeBodyInput).h(32).px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(11.5).text_color(t.foreground))
        .child(h_flex().justify_end().gap(6)
          .child(pillButton(t, "know-save-btn", "Save proposal", (_e, cx) => ctx.saveKnowledgeProposal(cx), {
            primary: true,
            disabled: readOnly || !String(ctx.knowledgeDraft?.title || "").trim() || !String(ctx.knowledgeDraft?.body || "").trim(),
          })))
    ))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(h_flex().justify_between().items_center()
        .child(div().text_size(11.5).font_semibold().text_color(t.accent).child("GLOBAL INVENTORY & PROTECTION"))
        .when(Boolean(invGlobal), el => el.child(
          statusBadge(t, (invGlobal.total_issues || 0) > 0 ? "held" : "verified", `${invGlobal.unique_asset_count ?? 0} ASSETS · ${invGlobal.total_issues ?? 0} ISSUES`)
        )))
      .when(!invGlobal, el => el.child(
        div().text_size(11.5).text_color(t.dim).child("Click Refresh inventory to load global asset protection and storage metrics.")
      ))
      .when(Boolean(invGlobal), el => el
        .child(div().text_size(11.5).text_color(t.foreground).child(
          `Projects tracked: ${invGlobal.project_count ?? 0} · Unique assets: ${invGlobal.unique_asset_count ?? 0} · Shared: ${(invGlobal.shared_asset_ids || []).length} · Managed: ${formatBytes(invGlobal.storage_consumption?.managed_bytes)} · External refs: ${formatBytes(invGlobal.storage_consumption?.referenced_external_bytes)}`
        ))
        .when(healthCats.length > 0, el2 => el2.child(
          h_flex().gap(6).flex_wrap().children(healthCats.map(([cat, list]) =>
            div().px(7).py(2).rounded(5).bg(t.raised).border_1().border_color(t.blocked)
              .text_size(11).text_color(t.blocked).child(`${cat.replace(/_/g, " ")}: ${list.length}`)
          ))
        ))
        .when(invConflicts.length > 0, el2 => el2.child(
          div().text_size(11).text_color(t.blocked).child(`Unresolved inventory sync conflicts: ${invConflicts.length} (review before resolving)`)
        ))
      ))
    .child(v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("PROJECT INVENTORIES"))
      .when(projects.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No project inventories loaded.")))
      .children(projects.map(p => {
        const pid = String(p.id ?? p.project_id ?? "");
        const name = String(p.data?.title ?? p.data?.name ?? p.name ?? pid);
        const boundWs = workspaces.find(w => w.project_id === pid && !w.data?.detached);
        const ws = boundWs?.data?.path ?? p.data?.workspace ?? p.workspace ?? "Knowledge-only (no folder bound)";
        const active = ctx.selectedProjectId === pid;
        return h_flex().id(`know-${pid}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6)
          .bg(active ? t.selected : t.raised).border_1().border_color(active ? t.accent : t.border)
          .child(div().text_size(m.text).font_medium().text_color(t.foreground).child(name))
          .child(div().flex_1().min_w(0).truncate().text_size(11).text_color(t.dim).child(String(ws)))
          .child(pillButton(t, `know-inspect-${pid}`, active ? "Inspecting" : "Inspect", (_e, cx) => ctx.inspectProjectInventory(pid, cx), {
            primary: active,
            disabled: readOnly,
          }))
          .child(pillButton(t, `know-comp-${pid}`, "Open companion", (_e, cx) => ctx.openCompanionFor(pid, cx)));
      })))
    .when(Boolean(invProject), el => el.child(
      v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.accent)
        .child(h_flex().justify_between().items_center()
          .child(div().text_size(11.5).font_semibold().text_color(t.accent).child(`PROJECT INVENTORY · ${invProject.project_id}`))
          .child(statusBadge(t, invProject.coverage?.status === "complete" ? "verified" : "partial", `COVERAGE: ${String(invProject.coverage?.status ?? "unknown").toUpperCase()}`)))
        .child(div().text_size(11.5).text_color(t.muted).child(
          `${invProject.folderless ? "Folderless project" : "Bound directory"} · ${(invProject.locations || []).length} location(s) · ${(invProject.assets || []).length} asset(s) · ${(invProject.sync_rules || []).length} sync rule(s)`
        ))
        .children(invPg.items.map((a, i) =>
          h_flex().id(`inv-asset-${a.asset_id ?? (invPg.start + i)}`).min_h(28).px(8).gap(8).items_center().rounded(5).bg(t.raised)
            .child(div().flex_1().min_w(0).truncate().text_size(11.5).text_color(t.foreground).child(`${a.name ?? a.asset_id} (${a.asset_type ?? "asset"})`))
            .child(div().text_size(11).text_color(a.protection_status === "unprotected" || a.protection_status === "local_only" ? t.blocked : t.done)
              .child(String(a.protection_status ?? "unknown").replace(/_/g, " ")))
            .child(div().text_size(11).text_color(t.dim).child(String(a.availability ?? "unknown")))
        ))
        .when(Boolean(invPager), elP => elP.child(invPager))
    ))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.muted).child(`KNOWLEDGE RECORDS (${knowledgeItems.length})`))
      .when(knowledgeItems.length === 0, el => el.child(
        div().text_size(11.5).text_color(t.dim).child("No knowledge records loaded for this query/filter.")
      ))
      .children(knowPg.items.map((k, i) => {
        const kid = String(k.id ?? `k-${knowPg.start + i}`);
        const status = String(k.data?.status ?? "proposed");
        return v_flex().id(`krec-${kid}`).px(8).py(6).gap(3).rounded(6).bg(t.raised).border_1().border_color(t.border)
          .child(h_flex().gap(8).items_center()
            .child(div().flex_1().min_w(0).truncate().text_size(m.text).font_medium().text_color(t.foreground).child(String(k.data?.title ?? kid)))
            .child(statusBadge(t, status === "accepted" ? "verified" : "held", status.toUpperCase()))
            .child(pillButton(t, `krec-hist-${kid}`, "History", (_e, cx) => ctx.inspectRecordHistory(k.project_id, "knowledge", kid, cx), { disabled: readOnly })))
          .when(Boolean(k.data?.body), el2 => el2.child(
            div().text_size(11).text_color(t.dim).truncate().child(String(k.data.body))
          ));
      }))
      .when(Boolean(knowPager), elP => elP.child(knowPager)));
}

// ---------------------------------------------------------------------------
// 6. Workforce
// ---------------------------------------------------------------------------

export function renderWorkforceView(ctx, t, m, liveAgents) {
  const snap = ctx.snapshot || {};
  const workers = normalizeItems(snap.workers);
  const wPg = paginateSlice(workers, ctx.workforcePage || 1, 25);
  const wPager = renderPager(t, "wrk-pg", wPg, (p, cx) => { ctx.workforcePage = p; cx.notify(); }, "workers");
  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(t, m, "Workforce & Sessions", `${workers.length} runtime workers · ${liveAgents.length} Herdr agents`))
    .child(v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("RUNTIME WORKERS"))
      .when(wPg.items.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No active runtime workers reported.")))
      .children(wPg.items.map((w, i) =>
        h_flex().id(`wrk-${wPg.start + i}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
          .child(div().text_size(11).text_color(t.accent).child(String(w.state ?? w.data?.state ?? "unknown").toUpperCase()))
          .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(String(w.name ?? w.data?.name ?? w.id ?? "worker")))
          .child(div().text_size(11).text_color(t.dim).child(String(w.project_id ?? "unassigned")))
      ))
      .when(Boolean(wPager), elP => elP.child(wPager)))
    .child(v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("HERDR AGENTS (NATIVE TERMINALS)"))
      .when(liveAgents.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No Herdr agents reporting status.")))
      .children(liveAgents.slice(0, 50).map(a =>
        h_flex().id(`hagent-${a.address}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
          .child(div().text_size(11).text_color(t[a.status] ?? t.muted).child(String(a.status).toUpperCase()))
          .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(`${a.space_name} / ${a.tab_name}`))
          .child(div().text_size(11).text_color(t.dim).child(a.address))
      )));
}

// ---------------------------------------------------------------------------
// 7. Machines & Transport Health (NEW)
// ---------------------------------------------------------------------------

export function renderMachinesView(ctx, t, m) {
  const readOnly = !ctx.client.isConnected();
  const machines = Array.isArray(ctx.machineList) ? ctx.machineList : [];
  const selectedId = ctx.selectedMachineId || null;
  const mh = ctx.machineHealth || null;
  const diag = ctx.machineDiagnose || null;
  const peerSt = ctx.peerStatus || null;
  const integrity = peerSt?.integrity && typeof peerSt.integrity === "object" ? peerSt.integrity : null;
  const peers = Array.isArray(peerSt?.peers) ? peerSt.peers : [];
  const conflicts = Array.isArray(ctx.peerConflicts) ? ctx.peerConflicts : [];
  const invHealth = ctx.inventoryHealth || null;
  const localStatus = ctx.machineLocalStatus || null;
  const sample = mh?.sample || {};
  const protection = mh?.protection || null;
  const findings = mh?.findings && typeof mh.findings === "object" ? Object.entries(mh.findings) : [];
  const components = sample.components && typeof sample.components === "object" ? Object.entries(sample.components) : [];

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Machines & Transport",
      `${machines.length} enrolled · ${peers.length} peer(s) · ${conflicts.length} conflict(s)`,
      h_flex().gap(6)
        .child(pillButton(t, "mach-reload", "Refresh", (_e, cx) => ctx.loadMachinesAndTransport(cx), {
          primary: true,
          disabled: readOnly,
        }))
        .when(Boolean(selectedId || mh?.device_id), el => el.child(
          pillButton(t, "mach-diag", "Diagnose", (_e, cx) => ctx.diagnoseMachine(selectedId || mh.device_id, cx), {
            disabled: readOnly,
            hint: "Run read-only machine.diagnose on selected device",
          })
        ))
    ))
    .when(Boolean(integrity), el => {
      const iState = String(integrity.state || "pending");
      const iTone = iState === "failed" ? "failed" : iState === "verified" ? "verified" : iState === "checking" ? "connecting" : "partial";
      return v_flex().gap(5).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(iState === "failed" ? (t.ansi1 ?? t.blocked) : t.border)
        .child(h_flex().justify_between().items_center()
          .child(div().text_size(11.5).font_semibold().text_color(t.accent).child("LOCAL REVISION INTEGRITY"))
          .child(statusBadge(t, iTone, `INTEGRITY: ${iState.toUpperCase()}`)))
        .child(div().text_size(11.5).text_color(t.foreground).child(
          `Checked: ${integrity.checked ?? 0}${integrity.through_sequence !== undefined ? ` / seq ${integrity.through_sequence}` : ""} · Last verified: ${formatTimestamp(integrity.last_verified)}${integrity.next_check ? ` · Next check: ${formatTimestamp(integrity.next_check)}` : ""}`
        ))
        .when(Boolean(integrity.error), elE => elE.child(
          div().text_size(11.5).text_color(t.ansi1 ?? t.blocked).child(String(integrity.error))
        ));
    })
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.accent).child("ENROLLED MACHINES"))
      .when(machines.length === 0, el => el.child(
        div().text_size(11.5).text_color(t.dim).child("No machine list loaded yet. Click Refresh to query machine.list & peer.status.")
      ))
      .children(machines.map(dev => {
        const did = String(dev.device_id ?? "");
        const active = (selectedId || mh?.device_id) === did;
        const label = dev.alias ? `${dev.alias} (${did.slice(0, 10)})` : did;
        const st = dev.revoked ? "revoked" : dev.local ? "local" : "verified";
        return h_flex().id(`mach-row-${did}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6)
          .bg(active ? t.selected : t.raised).border_1().border_color(active ? t.accent : t.border)
          .cursor_pointer().on_click((_e, cx) => ctx.inspectMachine(did, cx))
          .child(statusBadge(t, st, dev.local ? "LOCAL" : dev.revoked ? "REVOKED" : "PEER"))
          .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(label))
          .child(pillButton(t, `mach-inspect-${did}`, active ? "Selected" : "Inspect", (_e, cx) => {
            cx.stop_propagation();
            ctx.inspectMachine(did, cx);
          }, { primary: active, disabled: readOnly }));
      })))
    .when(Boolean(mh), el => el.child(
      v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(mh.state === "online" ? t.border : t.blocked)
        .child(h_flex().justify_between().items_center()
          .child(div().text_size(11.5).font_semibold().text_color(t.accent).child(`MACHINE HEALTH · ${mh.alias || mh.device_id}`))
          .child(h_flex().gap(6)
            .child(statusBadge(t, mh.state || "unknown"))
            .child(statusBadge(t, mh.link || "unknown", `LINK: ${String(mh.link || "unknown").toUpperCase()}`))))
        .child(div().text_size(11.5).text_color(t.foreground).child(
          `OS: ${sample.os || localStatus?.os || "unknown"} ${sample.arch || localStatus?.arch || ""} · CPU: ${sample.cpu_count ?? localStatus?.cpu_count ?? "?"} · Free disk: ${formatBytes(sample.free_bytes ?? localStatus?.free_bytes)} · DB: ${formatBytes(sample.database_bytes ?? localStatus?.database_bytes)}`
        ))
        .child(div().text_size(11).text_color(t.dim).child(
          `Last verified: ${formatTimestamp(mh.last_verified)} · Active workloads: ${sample.active ?? 0} · Known conflicts: ${mh.conflicts_known_locally ?? 0}${mh.copies_unverified ? " · Remote copies unverified" : ""}`
        ))
        .when(findings.length > 0, el2 => el2.child(
          h_flex().gap(5).flex_wrap().children(findings.map(([k, count]) =>
            div().px(6).py(2).rounded(4).bg(t.raised).border_1().border_color(t.blocked)
              .text_size(11).text_color(t.blocked).child(`${k.replace(/_/g, " ")}${count > 1 ? ` (${count})` : ""}`)
          ))
        ))
        .when(components.length > 0, el2 => el2.child(
          h_flex().gap(6).flex_wrap().items_center()
            .child(div().text_size(11).text_color(t.dim).child("Components:"))
            .children(components.map(([name, info]) =>
              div().px(7).py(2).rounded(5).bg(t.raised).border_1().border_color(t.border)
                .text_size(11).text_color(info?.discoverable ? t.done : t.dim)
                .child(`${name}: ${info?.installed || (info?.discoverable ? "found" : "missing")}`)
            ))
        ))
        .when(Boolean(protection), el2 => el2.child(
          div().text_size(11).text_color(t.muted).child(
            `Protection (${protection.coverage ?? "known"}): ${protection.known_unique_originals ?? 0} unique original(s) · ${protection.originals_unconfirmed ?? 0} unconfirmed · backup verified: ${formatTimestamp(protection.independent_backup_verified)} · tested restore: ${formatTimestamp(protection.tested_restore)}`
          )
        ))
        .when(Boolean(diag), el2 => el2.child(
          v_flex().p(8).gap(4).rounded(6).bg(t.raised).border_1().border_color(t.accent)
            .child(div().text_size(11).font_semibold().text_color(t.accent).child("DIAGNOSTICS (READ-ONLY)"))
            .child(div().text_size(11).text_color(t.foreground).child(`Recommended checks: ${formatHumanValue(diag.checks)}`))
            .when(Array.isArray(diag.possible_causes) && diag.possible_causes.length > 0, el3 => el3.child(
              div().text_size(11).text_color(t.blocked).child(`Possible causes: ${formatHumanValue(diag.possible_causes)}`)
            ))
            .child(div().text_size(11).text_color(t.dim).child(String(diag.remedy || "")))
        ))
    ))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(h_flex().justify_between().items_center()
        .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("PEER TRANSPORT & REPLICATION"))
        .when(Boolean(peerSt), el => el.child(
          div().text_size(11).text_color(t.dim).child(
            `seq ${peerSt.sequence ?? 0} · policy epoch ${peerSt.projection_epoch ?? 0} · cleanup pending: ${peerSt.cleanup_pending ? "yes" : "no"}`
          )
        )))
      .when(peers.length === 0, el => el.child(
        div().text_size(11.5).text_color(t.dim).child("No remote peers enrolled. Use the local owner CLI to manage peers.")
      ))
      .children(peers.map((p, i) => {
        const r = p.route && typeof p.route === "object" ? p.route : {};
        const transport = r.transport || (r.host ? "tcp" : "none");
        const role = r.receiver === true ? "receiver" : r.receiver === false ? "sender" : r.server === true ? "server" : r.server === false ? "client" : "n/a";
        const targetText = r.route || (r.host ? `${r.host}:${r.port}` : "unconfigured");
        const hasProgress = typeof r.sent === "number" || typeof r.remaining === "number";
        const prog = formatProgressBar(r.sent, r.remaining, r.complete === true);
        const failures = typeof r.failures === "number" ? r.failures : 0;
        const badgeState = p.revoked
          ? "revoked"
          : (failures > 0 || Boolean(r.error))
            ? "offline"
            : r.complete === true
              ? "verified"
              : (r.verified === true && !(r.remaining > 0))
                ? "verified"
                : r.remaining > 0
                  ? "connecting"
                  : r.enabled
                    ? "partial"
                    : "stopped";
        const badgeLabel = p.revoked
          ? "REVOKED"
          : (failures > 0 || Boolean(r.error))
            ? `FAILURES (${failures})`
            : r.complete === true
              ? "COMPLETE"
              : r.remaining > 0
                ? `SYNCING ${prog.pct}%`
                : r.verified === true
                  ? "VERIFIED"
                  : r.enabled
                    ? "UNCONFIRMED"
                    : "DISABLED";

        return v_flex().id(`peer-row-${p.device_id ?? i}`).px(8).py(7).gap(4).rounded(6).bg(t.raised)
          .border_1().border_color((p.revoked || failures > 0 || Boolean(r.error)) ? t.blocked : r.complete ? t.done : t.border)
          .child(h_flex().justify_between().items_center()
            .child(div().text_size(11.5).font_medium().text_color(t.foreground).child(String(p.device_id ?? "")))
            .child(h_flex().gap(5)
              .child(div().px(6).py(1).rounded(4).bg(t.surface).text_size(10.5).text_color(t.accent).child(`${transport} · ${role}`))
              .child(statusBadge(t, badgeState, badgeLabel))))
          .child(div().text_size(11).text_color(t.dim).truncate().child(
            `Target: ${targetText}${r.wake ? ` · wake: ${r.wake}` : ""} · verified: ${r.verified === true ? "yes" : "no"} · last verified: ${formatTimestamp(r.last_verified)} · failures: ${failures}`
          ))
          .when(hasProgress, elP => elP.child(
            div().text_size(11).text_color(r.complete ? t.done : t.accent).child(
              `Progress [${prog.bar}] ${prog.pct}% · sent ${prog.sent} · remaining ${prog.remaining} · complete: ${r.complete ? "yes" : "no"}`
            )
          ))
          .when(Boolean(r.error), elE => elE.child(
            div().text_size(11).text_color(t.ansi1 ?? t.blocked).truncate().child(`Route error: ${String(r.error)}`)
          ))
          .when(Boolean(p.next_action), elN => elN.child(
            div().text_size(11).text_color(t.blocked).truncate().child(String(p.next_action))
          ));
      })))
    .when(Boolean(invHealth), el => el.child(
      h_flex().px(10).py(6).justify_between().items_center().rounded(7).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(11.5).text_color(t.muted).child(`Inventory health across devices: ${invHealth.total_issues ?? 0} issue(s)`))
        .child(pillButton(t, "mach-jump-inv", "Open Inventory", (_e, cx) => ctx.setActivity("knowledge", cx)))
    ));
}

// ---------------------------------------------------------------------------
// 8. Activity & Undo (NEW)
// ---------------------------------------------------------------------------

export function renderActivityView(ctx, t, m) {
  const readOnly = !ctx.client.isConnected();
  const changes = Array.isArray(ctx.recentChanges) ? ctx.recentChanges : [];
  const histTarget = ctx.historyTarget || null;
  const revisions = Array.isArray(ctx.recordHistory) ? ctx.recordHistory : [];
  const undoPrev = ctx.undoPreview || null;
  const effects = Array.isArray(ctx.recentEffects) ? ctx.recentEffects : [];
  const jobs = Array.isArray(ctx.recentJobs) ? ctx.recentJobs : [];
  const jobExcs = Array.isArray(ctx.recentJobExceptions) ? ctx.recentJobExceptions : [];
  const actPg = paginateSlice(changes, ctx.actPage || 1, 25);
  const actPager = renderPager(t, "act-chg-pg", actPg, (p, cx) => { ctx.actPage = p; cx.notify(); }, "changes");

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Activity & Undo",
      `${changes.length} recent change(s) · ${effects.length} effect(s) · ${jobs.length} job(s)`,
      h_flex().gap(6)
        .child(pillButton(t, "act-reload", "Refresh", (_e, cx) => ctx.loadActivityView(cx), {
          primary: true,
          disabled: readOnly,
        }))
    ))
    .when(Boolean(ctx.outcomeLookupInput), el => el.child(
      h_flex().gap(6).items_center().p(8).rounded(7).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(11).text_color(t.dim).child("Operation lookup:"))
        .child(Input.new(ctx.outcomeLookupInput).h(26).flex_1().px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(11.5).text_color(t.foreground))
        .child(pillButton(t, "act-lookup-btn", "Check request_id", (_e, cx) => ctx.lookupOperationId(cx), { disabled: readOnly }))
        .when(Boolean(ctx.outcomeLookupResult), el2 => el2.child(
          div().text_size(11).text_color(t.accent).child(formatHumanValue(ctx.outcomeLookupResult))
        ))
    ))
    .when(Boolean(undoPrev), el => el.child(
      v_flex().p(m.pad).gap(6).rounded(8).bg(t.surface).border_1().border_color(t.blocked)
        .child(h_flex().justify_between().items_center()
          .child(statusBadge(t, "held", "UNDO PREVIEW ONLY"))
          .child(pillButton(t, "undo-clear", "Dismiss", (_e, cx) => { ctx.undoPreview = null; cx.notify(); })))
        .child(div().text_size(11.5).text_color(t.foreground).child(
          `${undoPrev.kind} ${undoPrev.id} (project ${undoPrev.project_id}) · restore fields: ${formatHumanValue(undoPrev.restore)} · held fields: ${formatHumanValue(undoPrev.held)}`
        ))
        .child(div().text_size(11).text_color(t.dim).child(
          `before ${String(undoPrev.before || "").slice(0, 12)} → after ${String(undoPrev.after || "").slice(0, 12)} · expected ${String(undoPrev.expected || "").slice(0, 12)}${undoPrev.preview ? ` · token ${String(undoPrev.preview).slice(0, 16)}` : " · local diff preview"}`
        ))
        .child(div().text_size(11).text_color(t.blocked).child(
          "To apply this undo, pass the current preview to maven --root <data-directory> call activity.undo."
        ))
    ))
    .when(Boolean(histTarget), el => el.child(
      v_flex().p(m.pad).gap(6).rounded(8).bg(t.surface).border_1().border_color(t.accent)
        .child(h_flex().justify_between().items_center()
          .child(div().text_size(11.5).font_semibold().text_color(t.accent).child(`REVISION HISTORY · ${histTarget.kind} ${histTarget.id} (${revisions.length})`))
          .child(pillButton(t, "hist-close", "Close", (_e, cx) => { ctx.historyTarget = null; ctx.recordHistory = []; cx.notify(); })))
        .when(revisions.length === 0, el2 => el2.child(
          div().text_size(11.5).text_color(t.dim).child("No retained revisions for this record.")
        ))
        .children(revisions.map((rev, idx) => {
          const prevRev = idx > 0 ? revisions[idx - 1] : null;
          const canPreviewUndo = Boolean(prevRev) && ["task", "project", "knowledge"].includes(histTarget.kind);
          const summary = rev.data?.title || rev.data?.state || formatHumanValue(Object.keys(rev.data || {}));
          return h_flex().id(`rev-row-${idx}`).min_h(28).px(8).gap(8).items_center().rounded(5).bg(t.raised)
            .child(div().w(26).text_size(11).text_color(t.dim).child(`v${idx + 1}`))
            .child(div().w(84).text_size(11).font_semibold().text_color(t.accent).child(String(rev.revision || "").slice(0, 10)))
            .child(div().flex_1().min_w(0).truncate().text_size(11.5).text_color(t.foreground).child(`${summary}${rev.data?.state ? ` [${rev.data.state}]` : ""}`))
            .when(canPreviewUndo, el3 => el3.child(
              pillButton(t, `rev-undo-${idx}`, "Preview Undo", (_e, cx) => ctx.previewUndo(histTarget, prevRev, rev, cx), {
                disabled: readOnly,
                hint: "Compute exact field-level undo preview without mutating record",
              })
            ));
        }))
    ))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("RECENT STORE ACTIVITY"))
      .when(changes.length === 0, el => el.child(
        div().text_size(11.5).text_color(t.dim).child("No recent changes loaded. Click Refresh to read the local change log.")
      ))
      .children(actPg.items.map((ch, i) => {
        const kind = String(ch.kind ?? "record");
        const undoable = ["task", "project", "knowledge"].includes(kind);
        return h_flex().id(`chg-row-${actPg.start + i}`).min_h(28).px(8).gap(8).items_center().rounded(5).bg(t.raised)
          .child(div().w(84).text_size(11).font_semibold().text_color(t.accent).child(kind.toUpperCase()))
          .child(div().flex_1().min_w(0).truncate().text_size(11.5).text_color(t.foreground).child(String(ch.id ?? "")))
          .child(div().text_size(11).text_color(t.dim).truncate().child(String(ch.project_id ?? "")))
          .when(undoable, el2 => el2.child(
            pillButton(t, `chg-hist-${actPg.start + i}`, "History", (_e, cx) => ctx.inspectRecordHistory(ch.project_id, kind, ch.id, cx), { disabled: readOnly })
          ));
      }))
      .when(Boolean(actPager), elP => elP.child(actPager)))
    .when(effects.length > 0 || jobs.length > 0 || jobExcs.length > 0, el => el.child(
      v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(11.5).font_semibold().text_color(t.muted).child(`EFFECTS (${effects.length}) & JOBS (${jobs.length}) · ${jobExcs.length} EXCEPTION(S)`))
        .children(effects.slice(0, 6).map((fx, i) =>
          h_flex().id(`act-fx-${i}`).min_h(26).px(8).gap(8).items_center().rounded(5).bg(t.raised)
            .child(div().text_size(11).text_color(t.accent).child(String(fx.status ?? fx.data?.status ?? "effect").toUpperCase()))
            .child(div().flex_1().min_w(0).truncate().text_size(11.5).text_color(t.foreground).child(String(fx.id ?? fx.effect_id ?? `effect-${i + 1}`)))
        ))
        .children(jobExcs.slice(0, 4).map((ex, i) =>
          div().id(`act-jex-${i}`).px(8).py(4).rounded(5).bg(t.raised).text_size(11).text_color(t.blocked).truncate().child(formatHumanValue(ex))
        ))
    ));
}

// ---------------------------------------------------------------------------
// 9. System & Health
// ---------------------------------------------------------------------------

export function renderHealthView(ctx, t, m) {
  const health = ctx.snapshot?.health ?? {};
  const liveBuild = ctx.client.status === "connected" && ctx.snapshot?.instance_id === ctx.client.instanceId && health.mode;
  const extensions = Array.isArray(health.extensions) ? health.extensions : [];
  const services = health.services && typeof health.services === "object" ? Object.entries(health.services) : [];
  const heldNotices = ["inbox", "calendar", "plan"]
    .filter(k => typeof health[k] === "string" && health[k].trim())
    .map(k => ({ area: k.toUpperCase(), message: health[k] }));
  const conflicts = typeof health.conflicts === "number" ? health.conflicts : 0;
  const coverage = health.coverage ? formatHumanValue(health.coverage) : "unknown";
  const tProg = summarizeTransportProgress(ctx.peerStatus);

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "System & Health",
      "Loopback mutual-secret session · no OS owner proof assumed",
      h_flex().gap(6)
        .child(pillButton(t, "hlth-machines", "Machines", (_e, cx) => ctx.setActivity("machines", cx)))
        .child(pillButton(t, "hlth-activity", "Activity", (_e, cx) => ctx.setActivity("activity", cx)))
        .child(pillButton(t, "hlth-settings", "Settings", (_e, cx) => ctx.setActivity("settings", cx)))
    ))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.accent).child("SESSION BOUNDARY"))
      .child(div().text_size(m.text).text_color(t.foreground).child(
        `Status: ${ctx.client.status} · sequence=${ctx.client.sequence}${health.version ? ` · version=${health.version}` : ""}${ctx.client.lastLatencyMs !== null ? ` · latency ${ctx.client.lastLatencyMs}ms` : ""}`
      ))
      .child(div().text_size(m.text).text_color(liveBuild && health.dirty ? t.blocked : t.foreground).child(
        liveBuild ? `Running build: ${health.build_id ?? "unknown"} · ${health.mode}${health.dirty ? " · DIRTY" : ""}`
          : "Running build: unverified"
      ))
      .child(div().text_size(11.5).text_color(t.dim).child(`Runtime root: ${ctx.client.runtimeRoot}`))
      .child(div().text_size(11.5).text_color(t.dim).child(
        `Instance: ${ctx.client.instanceId ?? "unverified"} · coverage: ${coverage} · snapshots: ${ctx.snapshotCount ?? 0} (${formatBytes(ctx.lastSnapshotBytes ?? 0)}) · tickets: ${ctx.client.ticketFetchCount ?? 0} · owner_proof=false`
      ))
      .when(Boolean(tProg), el => el.child(
        div().text_size(11.5).text_color(tProg.integrityState === "failed" || tProg.failedRoutes > 0 ? t.blocked : t.muted).child(
          `Integrity: ${tProg.integrityState || "unknown"} (${tProg.integrityChecked} checked) · Peer routes: ${tProg.activeRoutes} active (${tProg.completeRoutes} complete, ${tProg.failedRoutes} failed)${tProg.total > 0 ? ` · Transfer [${tProg.bar}] ${tProg.pct}% (${tProg.remaining} remaining)` : ""}`
        )
      ))
      .when(conflicts > 0, el => el.child(statusBadge(t, "held", `${conflicts} CONFLICT(S) PENDING REVIEW`)))
      .when(Boolean(ctx.client.lastError), el => el.child(
        div().text_size(11.5).text_color(t.ansi1 ?? t.blocked).child(`Last error: ${ctx.client.lastError}`)
      )))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("ENABLED CAPABILITIES"))
      .when(extensions.length === 0, el => el.child(
        div().text_size(11.5).text_color(t.dim).child("Core public runtime only (no private extensions enabled).")
      ))
      .when(extensions.length > 0, el => el.child(
        h_flex().gap(6).flex_wrap().children(extensions.map(ext =>
          div().px(7).py(2).rounded(5).bg(t.raised).border_1().border_color(t.border)
            .text_size(11).text_color(t.accent).child(String(ext))
        ))
      )))
    .when(heldNotices.length > 0, el => el.child(
      v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.blocked)
        .child(div().text_size(11.5).font_semibold().text_color(t.blocked).child("HELD / ATTENTION NOTICES"))
        .children(heldNotices.map(n =>
          h_flex().gap(8).items_center().px(6).py(4).rounded(5).bg(t.raised)
            .child(statusBadge(t, "held", n.area))
            .child(div().flex_1().min_w(0).text_size(11.5).text_color(t.foreground).child(n.message))
        ))
    ))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("BACKGROUND SERVICES"))
      .when(services.length === 0, el => el.child(div().text_size(11.5).text_color(t.dim).child("No background services reported.")))
      .children(services.map(([name, state]) =>
        h_flex().min_h(26).justify_between().items_center().px(8).rounded(5).bg(t.raised)
          .child(div().text_size(11.5).text_color(t.foreground).child(name))
          .child(statusBadge(t, state === "started" ? "started" : state === "stopped" ? "stopped" : "held", formatHumanValue(state).toUpperCase()))
      )));
}

// ---------------------------------------------------------------------------
// 10. Settings (NEW)
// ---------------------------------------------------------------------------

function accessCard(ctx, t, m) {
  const access = ctx.access;
  const card = v_flex().gap(8).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
    .child(div().text_size(11.5).font_semibold().text_color(t.accent).child("1Password access"))
    .child(div().text_size(11.5).text_color(t.foreground).child("Which vaults can MAVEN use across your projects on this machine?"));
  if (!access || !ctx.client.isConnected() || access.session !== ctx.client.sessionId) {
    return card.child(div().text_size(11).text_color(t.dim).child("Current access unavailable. Connect and refresh Settings."));
  }
  const labels = { full: "Full", restricted: "Restricted", disabled: "Disabled" };
  const current = labels[access.policy.mode] || "Not configured · no access";
  return card
    .child(div().text_size(11.5).text_color(t.foreground).child(`Current access: ${current}`))
    .child(div().text_size(11).text_color(t.muted).child("Full includes all vaults your desktop account can access. Restricted allows only listed vaults."))
    .child(div().text_size(11).text_color(t.muted).child("Background work requires a service account. Disabled blocks new 1Password reads, setup and rotation for both."))
    .child(div().text_size(11).text_color(t.muted).child("Cached sessions and work in progress continue. OAuth grants are not revoked."))
    .child(h_flex().gap(6).items_center().children(Object.keys(labels).map(mode =>
      pillButton(t, `set-access-${mode}`, labels[mode], (_e, cx) => {
        access.mode = mode;
        access.notice = "";
        cx.notify();
      }, { primary: access.mode === mode, disabled: access.saving }))))
    .when(access.mode === "restricted" && !access.saving, el => el
      .child(div().text_size(11).text_color(t.muted).child("Vault IDs only, separated by commas or spaces. Never enter secrets."))
      .child(Input.new(access.input).h(28).w_full().px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(11.5).text_color(t.foreground)))
    .child(h_flex().gap(6).items_center()
      .child(pillButton(t, "set-access-save", "Save access", (_e, cx) => ctx.saveAccess(cx), {
        primary: true, disabled: access.saving || access.mode === "unconfigured",
      }))
      .when(Boolean(access.notice), el => el.child(div().text_size(11).text_color(t.foreground).child(access.notice))));
}

export function renderSettingsView(ctx, t, m, layoutOpts = {}) {
  const readOnly = !ctx.client.isConnected();
  const info = ctx.settingsData || {};
  const skills = Array.isArray(info.skills) ? info.skills : [];
  const rules = Array.isArray(info.rules) ? info.rules : [];
  const vaultSources = Array.isArray(info.vaultSources) ? info.vaultSources : [];

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Settings",
      "Local runtime connection · 1Password access · UI preferences · catalog status",
      h_flex().gap(6)
        .child(pillButton(t, "set-ping", "Ping", (_e, cx) => ctx.pingRuntime(cx), { disabled: readOnly }))
        .child(pillButton(t, "set-reconnect", "Reconnect", (_e, cx) => ctx.reconnectNow(cx), { primary: readOnly }))
        .child(pillButton(t, "set-reload", "Refresh", (_e, cx) => ctx.loadSettingsView(cx), { disabled: readOnly }))
    ))
    .child(v_flex().gap(8).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.accent).child("RUNTIME CONNECTION"))
      .child(div().text_size(11.5).text_color(t.foreground).child(
        `Helper binary: ${ctx.client.helperBin} · Status: ${ctx.client.status} · Connected: ${ctx.client.isConnected() ? "yes" : "no"} · Attempts: ${ctx.client.reconnectAttempts}${ctx.client.lastLatencyMs !== null ? ` · Ping: ${ctx.client.lastLatencyMs}ms` : ""}`
      ))
      .when(Boolean(ctx.client.lastError), el => el.child(
        div().text_size(11.5).text_color(t.ansi1 ?? t.blocked).child(`Last error: ${ctx.client.lastError}`)
      ))
      .when(Boolean(ctx.runtimeRootInput), el => el.child(
        h_flex().gap(6).items_center()
          .child(div().text_size(11).text_color(t.dim).child("Data directory:"))
          .child(Input.new(ctx.runtimeRootInput).h(28).flex_1().px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(11.5).text_color(t.foreground))
          .child(pillButton(t, "set-apply-root", "Apply & Reconnect", (_e, cx) => ctx.applyRuntimeRoot(cx), {
            primary: true,
            hint: "Save the local service data directory and reconnect",
          }))
      )))
    .child(accessCard(ctx, t, m))
    .child(v_flex().gap(8).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.accent).child("WORKSPACE PREFERENCES (LOCAL UI STATE)"))
      .child(div().text_size(11.5).text_color(t.muted).child(
        `Herdr layout options — density: ${layoutOpts.density || "comfortable"} · panel: ${layoutOpts.nexus_panel || "side"} · sidebar button: ${layoutOpts.sidebar_button || "rail"} (adjust in Herdr Settings > Look)`
      ))
      .child(h_flex().gap(6).items_center()
        .child(div().text_size(11).text_color(t.dim).child("Tasks per page:"))
        .children([25, 50, 100].map(sz =>
          pillButton(t, `set-tpg-${sz}`, String(sz), (_e, cx) => ctx.updateUiPreference("tasksPageSize", sz, cx), {
            primary: (ctx.tasksPageSize || 50) === sz,
          })
        )))
      .child(h_flex().gap(6).items_center()
        .child(div().text_size(11).text_color(t.dim).child("Inbox page size:"))
        .children([25, 50, 100].map(sz =>
          pillButton(t, `set-pg-${sz}`, String(sz), (_e, cx) => ctx.updateUiPreference("inboxPageSize", sz, cx), {
            primary: ctx.inboxPageSize === sz,
          })
        )))
      .child(h_flex().gap(6).items_center()
        .child(div().text_size(11).text_color(t.dim).child("Calendar defaults:"))
        .child(pillButton(t, "set-cal-mirrors", ctx.calHideMirrors ? "Hide mirrors: On" : "Hide mirrors: Off", (_e, cx) => ctx.updateUiPreference("calHideMirrors", !ctx.calHideMirrors, cx), {
          primary: ctx.calHideMirrors,
        }))
        .child(pillButton(t, "set-cal-hidden", ctx.calIncludeHidden ? "Include hidden: On" : "Include hidden: Off", (_e, cx) => ctx.updateUiPreference("calIncludeHidden", !ctx.calIncludeHidden, cx), {
          primary: ctx.calIncludeHidden,
        })))
      .child(h_flex().gap(6).items_center()
        .child(div().text_size(11).text_color(t.dim).child("Agent filter:"))
        .children(["all", "local", "remote"].map(f =>
          pillButton(t, `set-mf-${f}`, f[0].toUpperCase() + f.slice(1), (_e, cx) => ctx.updateUiPreference("machineFilter", f, cx), {
            primary: ctx.machineFilter === f,
          })
        ))))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("SECURITY, RECOVERY & CATALOG (READ-ONLY)"))
      .child(div().text_size(11.5).text_color(t.foreground).child(
        `Skills: ${skills.length} · Rules: ${rules.length} · Vault sources: ${vaultSources.length}`
      ))
      .when(Boolean(info.recoveryAuthority), el => el.child(
        div().text_size(11).text_color(t.dim).truncate().child(`Recovery authority: ${formatHumanValue(info.recoveryAuthority)}`)
      ))
      .when(Boolean(info.secretStoreStatus), el => el.child(
        div().text_size(11).text_color(t.dim).truncate().child(`OS secret store: ${formatHumanValue(info.secretStoreStatus)}`)
      ))
      .when(Boolean(info.collectStatus), el => el.child(
        div().text_size(11).text_color(t.dim).truncate().child(`Collector: ${formatHumanValue(info.collectStatus)}`)
      ))
      .when(Boolean(info.localBindingReadiness), el => el.child(
        div().text_size(11).text_color(t.dim).truncate().child(`Local binding readiness: ${formatHumanValue(info.localBindingReadiness)}`)
      ))
      .when(Boolean(info.mailAdapterReadiness), el => el.child(
        div().text_size(11).text_color(t.dim).truncate().child(`Mail adapter readiness: ${formatHumanValue(info.mailAdapterReadiness)}`)
      ))
      .when(Boolean(info.templatesInfo), el => el.child(
        div().text_size(11).text_color(t.dim).truncate().child(`Templates ready: ${formatHumanValue(info.templatesInfo.exists)}`)
      ))
      .child(div().text_size(11).text_color(t.dim).child(
        "Secrets, credentials, peer enrollment, and protected approvals are never stored in UI state or editable over the UI socket."
      )));
}

// ---------------------------------------------------------------------------
// Discuss Handoff Banner
// ---------------------------------------------------------------------------

export function renderDiscussBanner(ctx, t, m) {
  const preview = ctx.discussPreview;
  const handoff = ctx.discussHandoff;
  if (!preview && !handoff) return null;
  const readOnly = !ctx.client.isConnected();
  const hasPartial = Boolean(
    preview && (
      (Array.isArray(preview.missing_ids) && preview.missing_ids.length > 0) ||
      (Array.isArray(preview.ambiguous_ids) && preview.ambiguous_ids.length > 0) ||
      preview.loaded_count === 0
    )
  );
  const rowsText = Array.isArray(preview?.row_numbers) && preview.row_numbers.length
    ? `rows [${preview.row_numbers.map(n => `#${n}`).join(", ")}]`
    : "no resolved rows";
  return v_flex().p(m.pad).gap(6).rounded(8).bg(t.surface).border_1().border_color(hasPartial ? t.blocked : t.accent)
    .child(h_flex().justify_between().items_center()
      .child(div().text_size(11.5).font_semibold().text_color(hasPartial ? t.blocked : t.accent).child(
        handoff ? `DISCUSS HANDOFF · ${handoff.handoff_id}` : "DISCUSS PREVIEW (READ-ONLY · NO AUTO-SEND)"
      ))
      .child(statusBadge(t, handoff ? handoff.status : preview.resolution_status)))
    .when(Boolean(preview), el => el.child(
      div().text_size(11.5).text_color(t.foreground).child(
        `Target: ${preview.target_kind === "project" ? `project ${preview.project_id}` : "verified Nexus leader"} · ${rowsText} · loaded ${preview.loaded_count} · missing ${(preview.missing_ids || []).length} · ambiguous ${(preview.ambiguous_ids || []).length} · digest ${String(preview.preview_digest).slice(0, 12)}`
      )
    ))
    .when(hasPartial && !handoff, el => el.child(
      div().text_size(11).text_color(t.blocked).child(
        "Partial or ambiguous selection cannot be staged. Resolve missing/ambiguous items and re-preview."
      )
    ))
    .when(Boolean(handoff?.receipt), el => el.child(
      div().text_size(11.5).text_color(t.done).child(
        `Harness receipt (${handoff.receipt.source}): loaded ${handoff.receipt.count} rows [${handoff.receipt.row_numbers.join(", ")}] · missing ${handoff.receipt.missing_ids.length}`
      )
    ))
    .child(h_flex().gap(8).justify_end()
      .child(pillButton(t, "disc-dismiss", "Clear", (_e, cx) => ctx.clearDiscuss(cx)))
      .when(Boolean(preview) && !handoff, el => el.child(
        pillButton(t, "disc-confirm", "Create read-only handoff", (_e, cx) => ctx.confirmDiscuss(cx), {
          primary: true,
          disabled: readOnly || hasPartial,
          hint: hasPartial ? "Partial or ambiguous selections cannot be staged" : "Stage read-only handoff bound to exact preview digest",
        })
      )));
}
