// Refined dark charcoal & restrained cyan/teal views for MAVEN // NEXUS.
// Supports daily work & system ops against real runtime UI contracts:
// - Today: pinned focus (focus.save), plan & capacity, quick task start/complete/reopen, commitments
// - Inbox: source-scoped Vault conversations, explicit sync and local decisions
// - Calendar: day/week/date navigation, overlays, hidden-calendar toggle, hide_mirrors, freshness & conflicts
// - Projects & Tasks: project creation (project.save), task CRUD/due/blockers/reopen/focus/history jump
// - Knowledge and Inventory share the project selection and saved workspace bindings.
// - Workforce: runtime workers & Herdr native terminal agents
// - Machines & Transport: machine.list, machine.health, machine.diagnose, machine.status, peer.status, peer.conflicts
// - Activity & Undo: changes.read log, record revision history, activity.undo preview only,
//   operation.lookup, effects/jobs summary
// - System & Health: session boundary, capabilities, held notices, background services
// - Settings: runtime root & reconnect/ping test, persisted non-sensitive UI preferences, catalog/vault/recovery status
// Zero raw JSON output and zero [object Object].

import { div } from "gpui-kit";
import { h_flex, v_flex, Input, Scrollbar } from "gpui-base";

export const ACTIVITIES = [
  { id: "today", label: "Today", glyph: "◈", projections: ["projects", "tasks", "plan", "calendar", "health"] },
  { id: "inbox", label: "Inbox", glyph: "✉", projections: ["inbox", "projects", "health"] },
  { id: "calendar", label: "Calendar", glyph: "▦", projections: ["calendar", "health"] },
  { id: "projects", label: "Projects & Tasks", glyph: "▤", projections: ["projects", "tasks", "health"] },
  { id: "knowledge", label: "Knowledge", glyph: "◇", projections: ["projects"] },
  { id: "inventory", label: "Inventory", glyph: "▧", projections: ["projects", "health"] },
  { id: "workforce", label: "Workforce", glyph: "◎", projections: ["workers", "projects", "health"] },
  { id: "machines", label: "Machines & Transport", glyph: "⬡", projections: ["health", "workers", "projects"] },
  { id: "activity", label: "Activity & Undo", glyph: "↺", projections: ["projects", "tasks", "plan", "health"] },
  { id: "health", label: "System & Health", glyph: "✚", projections: ["health", "workers", "projects"] },
  { id: "versions", label: "Versions", glyph: "≡", projections: ["health"] },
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

const sizes = [90, 100, 110, 125, 140];
let scale = 100;
export function setTextScale(value) {
  scale = sizes.includes(value) ? value : 100;
}

export function textSize(px) {
  return px * scale / 100;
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
    .child(div().text_size(textSize(11)).text_color(t.dim).child(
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
  let firstIssue = null;
  for (const p of peers) {
    const r = p?.route;
    if (hasRouteIssue(p)) {
      failedRoutes++;
      firstIssue ??= p;
    }
    if (!r?.enabled || p.revoked) continue;
    activeRoutes += 1;
    if (typeof r.sent === "number") totalSent += Math.max(0, r.sent);
    if (typeof r.remaining === "number") totalRemaining += Math.max(0, r.remaining);
    if (r.complete === true) completeRoutes += 1;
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
    firstIssue,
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

export function formatTimestamp(ts) {
  if (ts == null || ts === "") return "Unknown";
  if (typeof ts === "string" && !/(?:Z|[+-]\d{2}:?\d{2})$/i.test(ts)) return "Unknown";
  if (typeof ts !== "string" && typeof ts !== "number") return "Unknown";
  const d = new Date(typeof ts === "number" && ts < 1e12 ? ts * 1000 : ts);
  if (!Number.isFinite(d.getTime())) return "Unknown";
  const pad = n => String(n).padStart(2, "0");
  const offset = -d.getTimezoneOffset();
  const zone = `UTC${offset < 0 ? "-" : "+"}${pad(Math.floor(Math.abs(offset) / 60))}:${pad(Math.abs(offset) % 60)}`;
  const fraction = typeof ts === "string" ? ts.match(/(\.\d+)(?:Z|[+-]\d{2}:?\d{2})$/i)?.[1] || "" : "";
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}${fraction} ${zone}`;
}

export function taskDates(row) {
  const created = row.created_at ? `Created ${formatTimestamp(row.created_at)}`
    : row.added_on ? `Added ${row.added_on} (date only)`
    : row.created_by_time ? `Created by ${formatTimestamp(row.created_by_time)} (receipt)` : "Created Unknown";
  const updated = row.updated_at ? `Updated ${formatTimestamp(row.updated_at)}`
    : row.saved_by ? `Saved by ${formatTimestamp(row.saved_by)} (receipt)` : "Updated Unknown";
  return [created, updated, ...sourceDates(row), !row.updated_at && arrival(row)].filter(Boolean).join(" · ");
}

function sourceDates(row) {
  return [
    row.imported_on && `Imported ${row.imported_on} (date only)`,
    row.legacy_first_write && row.legacy_first_write !== row.legacy_written_at && `First retained write ${formatTimestamp(row.legacy_first_write)}`,
    row.legacy_written_at && `Legacy write ${formatTimestamp(row.legacy_written_at)}`,
  ];
}

function arrival(row) {
  const basis = { portfolio: "Portfolio import", cutover: "Local cutover", vault_import: "Vault import batch", opsimp: "Operations import batch" };
  return [row.imported_at && `${basis[row.import_basis] || "Import"} ${formatTimestamp(row.imported_at)}`,
    row.recorded_at && row.recorded_at !== row.imported_at && `Recorded here ${formatTimestamp(row.recorded_at)}`].filter(Boolean).join(" · ");
}

const eventLabels = {
  collected_at: "Message collected", archived_at: "Version archived", recorded_at: "Receipt recorded",
  timestamp: "Calendar activity", observed_at: "Event observed", last_attempt_at: "Sync attempted",
  last_synced_at: "Mirror last synced", updated_at: "Source updated",
  vault_checkpoint: "Checkpoint updated", vault_gap: "Coverage gap updated",
  vault_original_meta: "Original metadata updated", vault_attachment_segment: "Attachment index updated",
};

function revisionDate(row) {
  const when = row.updated_at ? `Authored ${formatTimestamp(row.updated_at)}`
    : row.saved_by ? `Saved by ${formatTimestamp(row.saved_by)} (receipt)` : null;
  const source = !row.parents?.length ? [!when && row.created_at && `Created ${formatTimestamp(row.created_at)}`,
    row.added_on && `Added ${row.added_on} (date only)`, ...sourceDates(row)] : [];
  const event = row.event_at && `${eventLabels[row.kind] || eventLabels[row.event_basis]} ${formatTimestamp(row.event_at)}`;
  return [when, ...source, event, arrival(row)].filter(Boolean).join(" · ") || "Time unknown";
}

function hasRouteIssue(peer) {
  const r = peer?.route;
  return !peer?.revoked && (r?.error || (r?.enabled && r.failures > 0));
}

export function routeIssue(ctx, peer) {
  const r = peer.route;
  const name = ctx.machineList?.find(m => m.device_id === peer.device_id)?.alias ||
    r.route || peer.device_id?.slice(0, 10) || "Peer";
  const offline = r.enabled && r.transport === "herdr" && r.route &&
    ctx.routeMachines?.some(m => m.name === r.route && m.layout === "unavailable");
  if (offline) return { label: `${name} offline`, remedy: "Reconnect this machine in Herdr → Settings → Machines, then refresh." };
  return { label: `${name} · ${r.enabled ? "Sync failed" : "Route unavailable"}`,
    remedy: r.error || "Check the connection and device pairing in Machines & Transport." };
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
  };
  const info = map[status] ?? { color: t.muted, sym: "·", text: label || String(status || "UNKNOWN").toUpperCase() };
  return h_flex().px(7).min_h(textSize(20)).gap(5).items_center().rounded(5).bg(t.raised).border_1().border_color(t.border).text_size(textSize(11)).text_color(info.color)
    .child(info.sym)
    .child(info.text);
}

export function pillButton(t, id, label, action, { primary = false, disabled = false, hint = null } = {}) {
  return h_flex().id(id).min_h(textSize(26)).px(10).items_center().rounded(6).border_1()
    .border_color(disabled ? t.border : primary ? t.solid : t.input)
    .bg(disabled ? t.surface : primary ? t.solid : t.raised)
    .text_color(disabled ? t.dim : primary ? t.solid_foreground : t.foreground).text_size(textSize(11.5)).font_medium()
    .when(Boolean(hint), node => node.tooltip(hint))
    .when(!disabled, node => node.cursor_pointer().hover(s => s.bg(primary ? t.accent : t.hover).text_color(primary ? t.accent_foreground : t.foreground)))
    .on_mouse_down("left", (_e, cx) => cx.stop_propagation())
    .on_click((event, cx) => { cx.stop_propagation(); if (!disabled) action(event, cx); })
    .child(label);
}

function inspectable(el, ctx, kind, record, extra = {}) {
  return el.cursor_pointer().on_click((_e, cx) => {
    cx.stop_propagation();
    ctx.openDetail(kind, record, cx, extra);
  });
}

function checkBox(t, id, checked, action, disabled = false) {
  return pillButton(t, id, checked ? "☑" : "☐", action, {
    primary: checked, disabled, hint: checked ? "Remove from selection" : "Add to selection",
  });
}

function sectionHeader(t, m, title, subtitle = null, right = null) {
  return h_flex().w_full().flex_wrap().gap(6).items_center().justify_between().pb(4).border_b(1).border_color(t.border)
    .child(h_flex().max_w_full().min_w(0).gap(8).flex_wrap().items_center()
      .child(div().max_w_full().text_size(textSize(m.head)).font_semibold().text_color(t.foreground).child(title))
      .when(Boolean(subtitle), el => el.child(div().max_w_full().text_size(textSize(11.5)).text_color(t.dim).child(subtitle))))
    .when(Boolean(right), el => el.child(right.max_w_full().flex_wrap()));
}

function capabilityBanner(t, m, title, message, status = "held") {
  return h_flex().p(m.pad).gap(10).items_center().rounded(8).bg(t.surface).border_1().border_color(t.blocked)
    .child(statusBadge(t, status, title))
    .child(div().flex_1().min_w(0).text_size(textSize(m.text)).text_color(t.foreground).child(message));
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
  const tasks = projectRows(ctx, snap.tasks);
  const calendar = ctx.calendarRows ?? normalizeItems(snap.calendar);
  const plan = projectRows(ctx, snap.plan);
  const projects = projectRows(ctx, snap.projects);
  const focusItems = projectRows(ctx, ctx.focusItems).filter(f => f?.data?.active !== false);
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
    ))
    .child(taskActions(ctx, t, "today"))
    .when(Boolean(planNotice), el => el.child(capabilityBanner(t, m, "PLAN HELD", planNotice)))
    .when(Boolean(cap), el => el.child(
      h_flex().px(10).py(6).gap(12).items_center().rounded(7).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(textSize(11)).font_semibold().text_color(t.accent).child("CAPACITY"))
        .child(div().flex_1().min_w(0).truncate().text_size(textSize(11.5)).text_color(t.foreground).child(formatHumanValue(cap)))
    ))
    .when(focusItems.length > 0, el => el.child(
      v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.accent)
        .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child("PINNED FOCUS"))
        .children(focusItems.map((f, i) =>
          inspectable(h_flex().id(`focus-pin-${f.id ?? i}`), ctx, "focus", f).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
            .child(div().text_size(textSize(11)).text_color(t.accent).child("■ FOCUS"))
            .child(div().flex_1().min_w(0).truncate().text_size(textSize(m.text)).text_color(t.foreground).child(f.data?.title || "Pinned task"))
            .child(div().text_size(textSize(11)).text_color(t.dim).child(affiliation(ctx, f)))
            .child(pillButton(t, `focus-unpin-${f.id ?? i}`, "Unpin", (_e, cx) => ctx.unpinFocusTask(f, cx), {
              disabled: readOnly,
              hint: "Unpin focus item via focus.save active:false (no deletion)",
            }))
        ))
    ))
    .when(plan.length > 0, el => el.child(
      v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child(`PLAN & FOCUS BLOCKS (${plan.length})`))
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
          return inspectable(h_flex().id(`plan-${planPg.start + i}`), ctx, "plan", b)
            .min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
            .child(div().text_size(textSize(11)).text_color(t.dim).child(affiliation(ctx, b)))
            .child(div().text_size(textSize(11)).text_color(b.category === "waiting" ? t.blocked : t.accent).child(tag))
            .child(div().flex_1().min_w(0).truncate().text_size(textSize(m.text)).text_color(t.foreground).child(String(b.title ?? b.label ?? "Block")))
            .child(div().text_size(textSize(11)).text_color(t.dim).truncate().child(formatPlanReason(b)));
        }))
        .when(Boolean(planPager), elP => elP.child(planPager))
    ))
    .child(
      v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
        .child(h_flex().justify_between().items_center()
          .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.muted).child("PRIORITY TASKS (SELECT WITHOUT MUTATING)"))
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
        .when(taskPg.items.length === 0, el => el.child(div().text_size(textSize(m.text)).text_color(t.dim).child("No tasks matching current filter.")))
        .children(taskPg.items.map((rec, idx) => renderTaskRow(ctx, t, m, rec, taskPg.start + idx + 1)))
        .when(Boolean(taskPager), elP => elP.child(taskPager))
    )
    .child(
      v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.muted).child("COMMITMENTS"))
        .when(calendar.length === 0, el => el.child(div().text_size(textSize(m.text)).text_color(t.dim).child("No calendar entries reported.")))
        .children(calendar.slice(0, 10).map((ev, i) =>
          inspectable(h_flex().id(`today-cal-${i}`), ctx, "event", ev).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
            .child(div().text_size(textSize(11)).text_color(t.dim).child(affiliation(ctx, ev)))
            .child(div().text_size(textSize(11)).text_color(ev.mirror ? t.dim : ev.conflict ? t.blocked : t.accent)
              .child(ev.mirror ? "◇ MIRROR" : ev.conflict ? "▲ CONFLICT" : `● ${String(ev.availability ?? "busy").toUpperCase()}`))
            .child(div().flex_1().min_w(0).truncate().text_size(textSize(m.text)).text_color(t.foreground).child(String(ev.title ?? ev.summary ?? "Private Busy")))
            .child(div().text_size(textSize(11)).text_color(t.dim).child(String(ev.local_start ?? ev.start ?? "")))
        ))
    );
}

// ---------------------------------------------------------------------------
// 2. Inbox — one source, only the conversations on screen.
// ---------------------------------------------------------------------------

function sourceName(meta) {
  const account = meta.account || meta.source;
  return [meta.label && meta.label !== account ? meta.label : "", account, meta.provider].filter(Boolean).join(" · ");
}

function lastSuccess(source) {
  const stamp = source.last_sync_at ?? source.last_success_at;
  if (!stamp && (source.status === "never_synced" || source.health === "never_synced")) return "Never";
  return formatTimestamp(stamp);
}

function sourceState(meta) {
  if (!meta.enabled) return "Disabled";
  if (meta.hold) return "Held";
  if (meta.sync?.status === "running") return "Syncing";
  if (["failed", "partial", "skipped"].includes(meta.sync?.status)) return meta.sync.status;
  return meta.health || (meta.last_sync_at ? "Unverified" : "Never synced");
}

function inboxHeader(ctx, t, m) {
  const box = ctx.inbox;
  const s = box.meta;
  const offline = !ctx.client.isConnected();
  const active = box.busy || box.loading || offline;
  const readOnly = ctx.client.scope !== "ui.read_write";
  const panel = v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
    .child(h_flex().gap(6).items_center().flex_wrap()
      .child(div().text_size(textSize(m.head)).font_semibold().text_color(t.foreground).child(s ? sourceName(s) : "Inbox"))
      .when(Boolean(s), el => el.child(statusBadge(t, s.hold ? "held" : s.health, sourceState(s)))))
    .when(Boolean(s), el => el.child(div().text_size(textSize(11.5)).text_color(t.muted)
      .child(`Last success: ${lastSuccess(s)} · Automatic: ${s.routing_conflict ? "Route conflict" : s.collector || "Not assigned"}`)))
    .child(h_flex().gap(6).items_center().flex_wrap()
      .child(pillButton(t, "source-choose", box.choosing ? "Close sources" : "Change source", (_e, cx) => {
        box.choosing = !box.choosing;
        if (box.choosing) ctx.sourceScroll.scroll_to_item(0);
        cx.notify();
      }, { disabled: offline || !box.sources.length || Boolean(box.settings) }))
      .when(Boolean(s), row => row
        .when(Boolean(s.can_connect), r => r.child(pillButton(t, "source-connect", "Connect with 1Password",
          (_e, cx) => ctx.connectGmail(cx), { primary: true, disabled: active || readOnly || Boolean(box.choosing || box.error),
            hint: "Link this Gmail account once for direct use and collection on this Mac. No messages are fetched now." })))
        .child(pillButton(t, "source-sync", box.pollAt || box.polling ? "Syncing…" : "Sync Source", (_e, cx) => ctx.syncSource(cx), {
          primary: true, disabled: active || readOnly || Boolean(box.pollAt || box.polling || box.error ||
            !s.can_sync || !s.enabled || !s.revision || s.hold || box.settings || box.choosing),
          hint: "Sync once on this machine without changing the automatic route.",
        }))
        .child(pillButton(t, "source-settings", box.settings ? "Cancel" : "Settings & troubleshoot",
          (_e, cx) => ctx.sourceSettings(cx), { disabled: offline || box.choosing }))))
    .when(Boolean(box.error), el => el.child(div().text_size(textSize(m.text)).text_color(t.blocked).child(box.error)))
    .when(Boolean(box.syncNotice), el => el.child(div().text_size(textSize(m.text)).text_color(t.muted).child(box.syncNotice)))
    .when(Boolean(box.error || box.syncNotice && !box.pollAt && !box.polling), el => el.child(
      pillButton(t, "source-refresh", "Refresh stored data", (_e, cx) => ctx.refreshSnapshot(cx), { disabled: active })))
    .when(Boolean(box.notice), el => el.child(div().text_size(textSize(m.text)).text_color(t.foreground).child(box.notice)));
  if (box.choosing) return panel.child(div().relative().flex_none()
    .h(Math.max(56, Math.min(300, (ctx.panelHeight || 600) - 230, box.sources.length * 58)))
    .child(v_flex().id("source-choices").absolute().inset_0().overflow_y_scroll().track_scroll(ctx.sourceScroll).gap(4)
      .children(box.sources.map(meta =>
        v_flex().id(`source-${meta.source}`).flex_none().min_h(46).p(8).gap(3).rounded(6).cursor_pointer()
          .bg(meta.source === box.source ? t.selected : t.raised).hover(style => style.bg(t.hover))
          .on_click((_e, cx) => ctx.chooseSource(meta, cx))
          .child(div().text_size(textSize(m.text)).font_medium().text_color(t.foreground).child(sourceName(meta)))
          .child(div().text_size(textSize(11)).text_color(t.muted)
            .child(`${sourceState(meta)} · Automatic: ${meta.routing_conflict ? "Route conflict" : meta.collector || "Not assigned"} · ${lastSuccess(meta)}`)))))
    .child(Scrollbar.vertical("source-choices").absolute().inset_0()));
  if (!s) return panel.child(div().text_size(textSize(m.text)).text_color(t.muted).child(
    box.loading ? "Loading sources…" : box.error ? "Check the source list and connection." : "No sources configured. Register a Vault source to begin."));
  if (s.routing_conflict || s.schedule_hold) {
    panel.child(div().text_size(textSize(11.5)).text_color(t.blocked).child([
      s.routing_conflict ? "Conflicting automatic routes. Review both assignments." : "Automatic sync on hold.",
      s.schedule_hold, s.can_sync && "Sync Source still runs once here.",
    ].filter(Boolean).join(" ")));
  }
  const reason = s.hold || (!s.enabled ? "Source disabled." : "");
  const warning = [reason, s.next_action, s.sync?.reason, s.sync?.next_action].filter(Boolean);
  if (warning.length || ["failed", "partial", "stale", "skipped", "delayed", "offline", "auth_required"].includes(sourceState(s))) {
    panel.child(div().text_size(textSize(11.5)).text_color(t.blocked)
      .child(`Showing stored data; sync may be incomplete. ${[...new Set(warning)].join(" ")}`.trimEnd()));
  }
  const { unavailable, indexing, other } = s.coverage;
  panel.child(h_flex().gap(6).items_center().flex_wrap()
    .child(pillButton(t, "source-coverage", `Coverage (${s.open_gaps}) ${box.coverageOpen ? "▴" : "▾"}`,
      (_e, cx) => ctx.toggleCoverage(cx), { hint: "Unresolved gaps in stored data for this source" }))
    .when(other > 0, row => row.child(div().text_size(textSize(11.5)).text_color(t.blocked)
      .child(`Other gaps needing attention: ${other}`))));
  if (box.coverageOpen) {
    panel.child(v_flex().gap(3).text_size(textSize(11.5)).text_color(t.muted)
      .child(`Unavailable message history: ${unavailable}. This does not prove deletion.`)
      .child(`Indexing gaps: ${indexing}. Affected messages may not appear in search.`)
      .when(!other, el => el.child("Other gaps: 0.")));
  }
  if (box.settings) {
    const draft = box.settings;
    panel.child(div().text_size(textSize(m.text)).text_color(t.muted)
      .child(`${s.source} · Last attempt: ${formatTimestamp(s.last_attempt_at)}`))
      .child(div().text_size(textSize(11.5)).text_color(t.muted)
        .child("Change the label or enable collection for this account. No sign-in or sync occurs on save."))
      .child(Input.new(ctx.sourceLabelInput).h(textSize(30)).px(8).rounded(5).bg(t.background).text_size(textSize(m.text)).text_color(t.foreground))
      .child(h_flex().gap(6).items_center().flex_wrap()
        .child(checkBox(t, "source-enabled", draft.enabled, (_e, cx) => { draft.enabled = !draft.enabled; cx.notify(); },
          active || readOnly || !s.supported || Boolean(box.pollAt || box.polling || box.error)))
        .child(div().text_size(textSize(m.text)).text_color(t.foreground).child("Enabled"))
        .child(pillButton(t, "source-save", "Save source", (_e, cx) => ctx.saveSource(cx), { primary: true, disabled: active || readOnly || Boolean(box.error) }))
        .child(pillButton(t, "source-recheck", "Recheck", (_e, cx) => ctx.refreshSnapshot(cx), { disabled: active }))
        .child(pillButton(t, "source-access", "1Password settings", (_e, cx) => {
          ctx.wsScrolls.settings.scroll_to_item(0);
          ctx.setActivity("settings", cx, true);
        })));
  }
  return panel;
}

function inboxAssociation(ctx, t, disabled, detail) {
  const target = ctx.inboxTargetProjectId;
  return h_flex().gap(6).items_center().flex_wrap()
    .child(pillButton(t, detail ? "inbox-detail-target" : "inbox-target",
      target ? `Associate with ${projectName(ctx, target)}` : "Choose association target",
      (_e, cx) => ctx.togglePicker("inbox", cx), { disabled }))
    .child(pillButton(t, detail ? "inbox-detail-assoc" : "inbox-bulk-assoc", "Associate Project",
      (_e, cx) => ctx.inboxAction({ add_projects: [target] }, cx, detail), {
        disabled: disabled || !target,
        hint: "Add local project links immediately, keeping existing associations.",
      }));
}

// Keep large secondary lists reachable without rendering every conflict or effect on each repaint.
function communicationRows(ctx, t, rows, pageKey, label, render) {
  const pg = paginateSlice(rows, ctx[pageKey] || 1, 8);
  const pager = renderPager(t, pageKey, pg, (page, cx) => {
    ctx[pageKey] = page;
    cx.notify();
  }, label);
  return v_flex().gap(4).children(pg.items.map(render)).when(Boolean(pager), el => el.child(pager));
}

function inboxActions(ctx, t, m, rows, detail = null) {
  const box = ctx.inbox;
  const state = detail || box;
  const disabled = !ctx.client.isConnected() || box.busy || box.loading || Boolean(box.error) || !rows.length;
  const mailbox = ["gmail", "outlook"].includes(box.meta.provider);
  const button = (id, title, patch, unavailable = false) => pillButton(t, `mail-${id}`, title,
    (_e, cx) => ctx.inboxAction(patch, cx, detail), { disabled: disabled || unavailable });
  const panel = v_flex().gap(6).p(8).rounded(6).bg(t.raised)
    .child(div().text_size(textSize(11.5)).font_medium().text_color(t.accent)
      .child(detail ? "This conversation only" : `${rows.length} checked on this page`))
    .child(h_flex().gap(6).flex_wrap()
      .when(hasCapability(ctx.snapshot, "reviewer"), el => el.child(pillButton(t, detail ? "reviewer-add-one" : "reviewer-add",
        detail ? "Add to Inbox Reviewer" : `Add to Inbox Reviewer (${rows.length})`, (_e, cx) => ctx.addToReviewer(cx, detail), {
          primary: true, disabled: disabled || rows.length > 100 || ctx.client.scope !== "ui.read_write",
          hint: rows.length > 100 ? "Add up to 100 conversations at once." : "Queue exactly these conversations for the local Inbox Reviewer." })))
      .when(projectRows(ctx, ctx.snapshot?.projects).length > 0, el => el.child(inboxAssociation(ctx, t, disabled, detail))))
    .child(div().text_size(textSize(11)).text_color(t.muted).child("Project links take effect locally now. Adding to the reviewer changes nothing."));
  if (detail && (detail.notice || box.error)) panel.child(div().text_size(textSize(m.text)).text_color(t.blocked).child(detail.notice || box.error));
  if (!mailbox) return panel;
  const input = detail ? ctx.detailFolderInput : ctx.inboxFolderInput;
  const folder = input.value().trim();
  const pending = rows.some(row => row.queued || row.stale);
  const stale = rows.some(row => row.stale);
  const protectedLabel = name => box.meta.provider === "gmail" &&
    /^(INBOX|TRASH|SPAM|SENT|DRAFT|CHAT|UNREAD|STARRED|IMPORTANT|CATEGORY_.*)$/i.test(name);
  const folders = (box.folders || []).filter(f => !protectedLabel(f) &&
    (!folder || f.toLowerCase().includes(folder.toLowerCase()))).slice(0, 6);
  return panel
    .child(div().text_size(textSize(11.5)).text_color(t.muted).child("Mail queue · local only, not applied to the mailbox"))
    .child(h_flex().gap(5).flex_wrap()
      .child(button("read", "Queue Read", { read_state: "read" }, stale))
      .child(button("unread", "Queue Unread", { read_state: "unread" }, stale))
      .child(button("trash", "Queue Trash", { action: "trash" }, stale))
      .when(pending, el => el
        .child(button("clear", "Clear queued", { action: "none", read_state: null }))
        .child(button("show", "Show queued changes", null, stale || rows.some(row => !row.queued || row.has_held_effect)))))
    .child(h_flex().gap(6).items_center().flex_wrap()
      .child(Input.new(input).h(textSize(28)).min_w(120).flex_1().px(8).rounded(5).bg(t.background).text_size(textSize(m.text)).text_color(t.foreground))
      .child(button("move", "Queue Move", { action: "move", folder }, !folder || stale || protectedLabel(folder))))
    .when(protectedLabel(folder), el => el.child(div().text_size(textSize(11)).text_color(t.blocked).child("Choose a non-system Gmail label.")))
    .when(folders.length > 0, el => el.child(h_flex().gap(5).flex_wrap().children(folders.map((name, i) =>
      pillButton(t, `mail-folder-${i}`, name, (_e, cx) => { input.set_value(name); cx.notify(); }, { disabled })))))
    .when(Boolean(state.preview), el => el
      .child(h_flex().gap(6).items_center().flex_wrap()
        .child(div().text_size(textSize(11.5)).text_color(t.blocked).child("Queued locally. Only the owner can apply mailbox changes outside Inbox."))
        .child(pillButton(t, "mail-dismiss", "Dismiss", (_e, cx) => { state.preview = null; cx.notify(); })))
      .children(state.preview.effects.map(effect => {
      const row = rows.find(r => r.key === effect.row_key);
      const destination = effect.target?.folder || effect.target?.folder_id;
      return div().text_size(textSize(m.text)).text_color(t.blocked).child(
        `${row?.title || effect.source} · ${formatHumanValue(effect.effect_kind)}${destination ? ` → ${destination}` : ""} · ${effect.refs.length} message(s)`);
    })));
}

function reviewerStatus(ctx, t) {
  const r = ctx.reviewer;
  const counts = [r.waiting && `${r.waiting} waiting${r.partial ? `, ${r.partial} partly read` : ""}`, `${r.read} read`,
    r.changed && `${r.changed} changed, add again`, r.restricted && `${r.restricted} restricted`].filter(Boolean);
  return h_flex().gap(6).items_center().flex_wrap()
    .child(pillButton(t, "reviewer-open", `Inbox Reviewer · ${counts.join(" · ")}`, (_e, cx) => ctx.openReviewer(cx),
      { disabled: !r.terminal, hint: "Go to the reviewer" }))
    .when(Boolean(r.detail), el => el.child(div().text_size(textSize(11.5)).text_color(
      ["starting", "busy", "notified"].includes(r.status) ? t.muted : t.blocked).child(r.detail)));
}

export function renderInboxView(ctx, t, m) {
  const box = ctx.inbox;
  const panel = v_flex().w_full().gap(m.gap);
  if (ctx.fixedProject || !hasCapability(ctx.snapshot, "inbox") || !hasCapability(ctx.snapshot, "collect")) {
    return panel.child(capabilityBanner(t, m, "Inbox unavailable", "Open the global Nexus view with Inbox and collection enabled."));
  }
  panel.child(inboxHeader(ctx, t, m));
  if (ctx.reviewer && ctx.reviewer.status !== "none") panel.child(reviewerStatus(ctx, t));
  if (!box.meta || box.choosing || box.settings) return panel;
  const disabled = !ctx.client.isConnected() || box.busy || box.loading;
  const selected = box.rows.filter(r => box.checked.get(r.key) === r.row_revision);
  const page = box.pagination;
  const start = (box.page - 1) * ctx.inboxPageSize;
  const pager = page && renderPager(t, "inbox-pages", { start, end: start + box.rows.length,
    page: box.page, totalPages: page.total_pages, total: page.total },
    (n, cx) => ctx.queryInbox(cx, n, box.filter, box.query), "conversations");
  return panel
    .child(h_flex().gap(6).items_center()
      .child(Input.new(ctx.inboxQueryInput).flex_1().min_w(0).h(textSize(30)).px(8).rounded(5).bg(t.surface).text_size(textSize(m.text)).text_color(t.foreground))
      .child(pillButton(t, "inbox-search", "Search", (_e, cx) => ctx.queryInbox(cx), { disabled }))
      .when(Boolean(box.query), el => el.child(pillButton(t, "inbox-reset", "Clear", (_e, cx) => {
        ctx.inboxQueryInput.set_value("");
        ctx.queryInbox(cx);
      }, { disabled }))))
    .child(h_flex().gap(5).flex_wrap().children(["all", "unread", "unassigned", "urgent", "held", "queued"].map(filter =>
      pillButton(t, `inbox-${filter}`, filter === "queued" ? `Queued (${box.queuedCount ?? 0})` :
        filter[0].toUpperCase() + filter.slice(1), (_e, cx) => ctx.queryInbox(cx, 1, filter),
      { primary: box.filter === filter, disabled }))))
    .when(Boolean(pager), el => el.child(pager))
    .when(Boolean(box.rows.length), el => el.child(h_flex().gap(6).items_center()
      .child(checkBox(t, "inbox-select-page", selected.length === box.rows.length,
        (_e, cx) => ctx.toggleInboxRow(null, cx), disabled || box.error))
      .child(div().text_size(textSize(11.5)).text_color(t.muted).child("Select page"))
      .when(selected.length > 0, row => row.child(pillButton(t, "inbox-clear", "Clear selection",
        (_e, cx) => { box.checked.clear(); box.preview = null; cx.notify(); }, { disabled })))))
    .when(selected.length > 0, el => el.child(inboxActions(ctx, t, m, selected)))
    .when(box.loading, el => el.child(div().text_size(textSize(11.5)).text_color(t.muted).child("Reading Vault…")))
    .when(!box.loading && !box.error && !box.rows.length, el => el.child(div().text_size(textSize(m.text)).text_color(t.muted)
      .child(box.filter !== "all" || box.query ? "No matching conversations." :
        box.meta.last_sync_at ? "No conversations in the stored Inbox." : "No stored conversations yet. Check source settings and sync.")))
    .children(box.rows.map(row => {
      const checked = box.checked.get(row.key) === row.row_revision;
      return inspectable(v_flex().id(`conversation-${row.key}`).gap(4).px(9).py(7).rounded(7)
        .bg(checked ? t.selected : t.surface).border_1().border_color(checked ? t.accent : t.border)
        .child(h_flex().items_center().gap(7)
          .child(checkBox(t, `check-${row.key}`, checked, (_e, cx) => ctx.toggleInboxRow(row, cx), disabled || box.error))
          .child(div().flex_1().min_w(0).truncate().text_size(textSize(m.text)).font_semibold().text_color(t.foreground)
            .child(row.title || row.subject || "Untitled conversation"))
          .child(div().text_size(textSize(11)).text_color(t.muted).child(`${row.message_count ?? 1} msg`)))
        .child(div().text_size(textSize(11)).text_color(t.muted).child([row.sender, row.received_at, row.provider_state?.read_state,
          row.urgent && "Urgent", row.incomplete && "Incomplete"].filter(Boolean).join(" · ")))
        .child(div().text_size(textSize(11.5)).text_color(t.accent).child(`Project: ${affiliation(ctx, row)}`))
        .when(Boolean(row.summary && row.summary !== row.title), el => el.child(
          div().text_size(textSize(m.text)).truncate().text_color(t.muted).child(row.summary)))
        .when(row.queued || row.stale || row.has_held_effect, el => el.child(div().text_size(textSize(11.5)).text_color(t.blocked)
          .child(row.stale ? "Stale · clear queued changes and re-check" : row.has_held_effect ? "Held" : `Queued: ${formatInboxAction(row)}`))),
      ctx, "inbox", row);
    }));
}

// ---------------------------------------------------------------------------
// 3. Calendar
// ---------------------------------------------------------------------------

function eventTime(ev) {
  const start = ev.local_start ?? ev.start;
  const end = ev.local_end ?? ev.end;
  return `${start} → ${end}${ev.all_day || ev.allDay ? " · all day" : ""}`;
}

function conflictLabel(conflict) {
  return [formatHumanValue(conflict.type), conflict.severity, conflict.acknowledged && "Acknowledged"]
    .filter(Boolean).join(" · ");
}

function calendarSourceToggle(ctx, t, src, id) {
  const sid = src.source_id ?? src.id;
  const active = !ctx.enabledCalendarSources || ctx.enabledCalendarSources.has(sid);
  return pillButton(t, id, active ? "Remove overlay" : "Add overlay",
    (_e, cx) => ctx.toggleCalendarSource(sid, cx), {
      disabled: !ctx.client.isConnected() || !hasCapability(ctx.snapshot, "calendar"),
      primary: active,
      hint: "Change the calendar view only, not the stored source.",
    });
}

export function renderCalendarView(ctx, t, m) {
  const snap = ctx.snapshot || {};
  const events = ctx.calendarRows ?? normalizeItems(snap.calendar);
  const sources = Array.isArray(ctx.calendarSources) ? ctx.calendarSources : [];
  const calNotice = typeof snap.health?.calendar === "string" ? snap.health.calendar : null;
  const calEnabled = hasCapability(snap, "calendar");
  const readOnly = !ctx.client.isConnected();
  const conflictCount = events.filter(ev => Boolean(ev.conflict)).length;
  const calViewMode = ctx.calViewMode || "day";
  const calDate = ctx.calDate || "";
  const freshness = ctx.calendarFreshness;
  const calConflicts = normalizeItems(ctx.calendarConflicts);
  const byKey = calConflicts.length ? new Map() : null;
  if (byKey) {
    for (const ev of events) if (ev.event_key) byKey.set(ev.event_key, ev);
  }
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
    .when(["stale", "incomplete"].includes(freshness?.overall_status), el => el.child(
      capabilityBanner(t, m, `${freshness.overall_status.toUpperCase()} CALENDAR`,
        "Stored events may be out of date. Check the source details before relying on availability.", "held")
    ))
    .when(calConflicts.length > 0, el => el.child(
      v_flex().p(8).gap(4).rounded(7).bg(t.surface).border_1().border_color(t.blocked)
        .child(div().text_size(textSize(11)).font_semibold().text_color(t.blocked).child(`CALENDAR CONFLICTS (${calConflicts.length})`))
        .child(communicationRows(ctx, t, calConflicts, "calConflictPage", "conflicts", (c, i) => {
          const involved = (c.events || []).map(ev => byKey.get(ev.event_key) || ev);
          const projects = new Set(involved.map(ev => affiliation(ctx, ev)));
          return inspectable(v_flex().id(`cal-conf-${i}`).px(6).py(4).gap(2).rounded(5)
            .child(div().text_size(textSize(11.5)).text_color(t.foreground).truncate().child(conflictLabel(c)))
            .child(div().text_size(textSize(11)).text_color(t.muted).truncate().child(c.explanation || involved.map(ev => ev.title).join(" / ")))
            .child(div().text_size(textSize(11)).text_color(t.accent).child([...projects].join(" / ") || affiliation(ctx, c))),
          ctx, "calendarConflict", c, { involved });
        }))
    ))
    .when(sources.length > 0, el => el.child(
      v_flex().gap(4).p(8).rounded(7).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(textSize(11)).text_color(t.dim).child("Overlays:"))
        .children(sources.map(src => {
          const sid = src.source_id ?? src.id;
          return inspectable(h_flex().id(`cal-src-${sid}`).px(6).py(4).gap(6).rounded(5).items_center()
            .child(v_flex().flex_1().min_w(0).gap(2)
              .child(div().text_size(textSize(m.text)).text_color(t.foreground).truncate().child(src.label ?? sid))
              .child(div().text_size(textSize(11)).text_color(src.stale ? t.blocked : t.muted)
                .child([affiliation(ctx, src, "Global"), src.status, src.hidden && "hidden"].filter(Boolean).join(" · "))))
            .child(calendarSourceToggle(ctx, t, src, `cal-toggle-${sid}`)),
          ctx, "calendarSource", src);
        }))
    ))
    .when(events.length === 0 && calEnabled && !calNotice, el => el.child(
      div().p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border).text_size(textSize(m.text)).text_color(t.dim)
        .child("No calendar occurrences in current view.")
    ))
    .children(calPg.items.map((ev, idx) => {
      const avail = String(ev.availability ?? "busy").toUpperCase();
      const stale = Boolean(ev.stale);
      const mirror = Boolean(ev.mirror);
      const conflict = Boolean(ev.conflict);
      const cancelled = ev.status === "cancelled";
      const sourceText = ev.source_label ?? ev.source_id ?? ev.source ?? "unknown source";
      const conflictText = conflict && Array.isArray(ev.conflict_types) && ev.conflict_types.length
        ? ` · conflict: ${ev.conflict_types.join(", ").replace(/_/g, " ")}`
        : "";
      const extras = [];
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

      return inspectable(h_flex().id(`cal-row-${ev.row_id ?? ev.event_key ?? idx}`).min_h(m.rowH + 6).px(10).py(6).gap(10).items_center().rounded(7)
        .bg(t.surface).border_1().border_color(conflict || stale ? t.blocked : t.border)
        .child(div().w(88).text_size(textSize(11)).font_semibold().text_color(badgeColor).child(badgeLabel))
        .child(v_flex().flex_1().min_w(0).gap(2)
          .child(div().text_size(textSize(m.text)).font_medium().truncate().text_color(t.foreground).child(String(ev.title ?? ev.summary ?? "Private Busy")))
          .child(div().text_size(textSize(11)).text_color(t.dim).truncate().child(
            `${sourceText} · ${eventTime(ev)}${extraText}${conflictText}`
          ))
          .child(div().text_size(textSize(11)).text_color(t.accent).truncate().child(`Project: ${affiliation(ctx, ev)}`))),
        ctx, "event", ev);
    }))
    .when(Boolean(calPager), elP => elP.child(calPager));
}

function renderCommunicationDetail(ctx, t, m, detail) {
  const { kind, record: item, extra } = detail;
  const body = v_flex().w_full().gap(m.gap).text_size(textSize(m.text)).text_color(t.foreground);
  const line = (...parts) => div().text_color(t.muted).child(parts.filter(Boolean).join(" · "));
  if (kind === "inbox") {
    const observed = item.provider_state;
    return body
      .child(line(sourceName(ctx.inbox.meta), item.message_count && `${item.message_count} message(s)`))
      .child(line(`Project: ${affiliation(ctx, item)}`, item.sender && `From: ${item.sender}`, item.received_at))
      .when(Boolean(item.summary && item.summary !== item.title), el => el.child(div().child(item.summary)))
      .child(line(`Observed: ${formatLocation(item.location)}`, observed?.read_state, item.observed_at,
        observed?.deleted && "Deleted", observed?.unavailable && "Unavailable", item.incomplete && "Incomplete"))
      .when(item.queued || item.stale, el => el.child(div().text_color(t.blocked)
        .child(item.stale ? "Stale · clear queued changes and re-check" : `Queued: ${formatInboxAction(item)}`)))
      .when(Boolean(item.detail), el => el.child(div().text_color(t.blocked).child(item.detail)))
      .child(inboxActions(ctx, t, m, [item], detail))
      .children((detail.messages || item.refs || []).map(msg => v_flex().gap(4).p(8).rounded(6).bg(t.raised)
        .child(line(msg.received_at, msg.sender, msg.id, msg.deleted && "Deleted", msg.unavailable && "Unavailable"))
        .when(!msg.deleted && !msg.unavailable, el => el
          .when(Boolean(msg.subject), row => row.child(div().font_semibold().child(msg.subject)))
          .when(Boolean(msg.body), row => row.child(div().child(msg.body))))))
      .children((item.task_links || []).map((link, i) => {
        const task = resourceTask(ctx, link.project_id, link.task_id);
        return task ? pillButton(t, `inbox-task-${i}`, `${affiliation(ctx, task)} · ${task.data.title}`,
          (_e, cx) => ctx.openDetail("task", task, cx)) : line("Linked task unavailable");
      }));
  }
  if (kind === "calendarSource") {
    return body
      .child(line(affiliation(ctx, item, "Global"), item.label, item.source_id, item.provider, item.role))
      .child(line(item.status, item.complete ? "Complete" : "Incomplete", item.hidden && "Hidden",
        item.exclude_from_availability && "Excluded from availability", item.error_category))
      .child(line(`Last success: ${lastSuccess(item)}`))
      .child(line(`Last attempt: ${formatTimestamp(item.last_attempt_at)}`))
      .child(calendarSourceToggle(ctx, t, item, "cal-detail-toggle-source"));
  }
  if (kind === "calendarConflict") {
    return body
      .child(line(conflictLabel(item)))
      .child(div().child(item.explanation))
      .children(extra.involved.map((ev, i) => inspectable(
        v_flex().id(`cal-conflict-event-${i}`).gap(3).rounded(6).bg(t.raised).p(8)
          .child(div().child(ev.title))
          .child(line(affiliation(ctx, ev), ev.source_label || ev.source_id, eventTime(ev))),
        ctx, "event", ev)))
      .children((item.resolution_options || []).map(option => line(option)));
  }
  const source = item.source_id && ctx.calendarSources.find(src => src.source_id === item.source_id);
  const conflicts = normalizeItems(ctx.calendarConflicts).filter(c => c.event_keys?.includes(item.event_key));
  return body
    .child(line(`Project: ${affiliation(ctx, item)}`, item.source_label || item.source_id, source?.status))
    .child(div().child(eventTime(item)))
    .when(Boolean(item.timezone), el => el.child(line(`Event time zone: ${item.timezone}`)))
    .child(line(item.status, item.availability, item.classification, item.response_status,
      item.mirror && "Mirror", item.hidden_source && "Hidden calendar", item.stale && "Stale"))
    .when(Boolean(item.prep_minutes || item.travel_minutes || item.buffer_before_minutes || item.buffer_after_minutes),
      el => el.child(line(item.prep_minutes && `Prep: ${item.prep_minutes}m`, item.travel_minutes && `Travel: ${item.travel_minutes}m`,
        item.buffer_before_minutes && `Before: ${item.buffer_before_minutes}m`, item.buffer_after_minutes && `After: ${item.buffer_after_minutes}m`)))
    .when(Boolean(item.task_ids?.length), el => el.child(line(`Tasks: ${item.task_ids.join(", ")}`)))
    .children(conflicts.map(c => line(conflictLabel(c), c.explanation)))
    .when(!conflicts.length && Boolean(item.conflict_types?.length), el => el.child(line(formatHumanValue(item.conflict_types))))
    .when(Boolean(source), el => el.child(h_flex().gap(6).flex_wrap()
      .child(pillButton(t, "cal-detail-source", "Source details", (_e, cx) => ctx.openDetail("calendarSource", source, cx)))
      .child(calendarSourceToggle(ctx, t, source, "cal-detail-overlay"))));
}

// ---------------------------------------------------------------------------
// 4. Projects & Tasks
// ---------------------------------------------------------------------------

function taskActions(ctx, t, key) {
  const pinned = ctx.pinnedTasks.size > 0;
  const tasks = pinned ? ctx.pinnedTasks : ctx.selectedTasks;
  const pid = tasks.values().next().value?.project_id;
  const single = pid && [...tasks.values()].every(row => row.project_id === pid);
  const disabled = !ctx.client.isConnected();
  return h_flex().items_center().gap(5).flex_wrap().when(tasks.size > 0, el => el
    .child(div().text_color(t.muted).text_size(textSize(11)).child(`${tasks.size} ${pinned ? "pinned" : "selected"}`))
    .child(pillButton(t, `${key}-task-pin`, pinned ? "Unpin tasks" : "Pin tasks", (_e, cx) => ctx.pinSelection(cx)))
    .when(!ctx.fixedProject, row => row.child(
      pillButton(t, `${key}-nexus`, "Discuss in Nexus", (_e, cx) => ctx.previewDiscuss("nexus", null, cx), { disabled })))
    .when(Boolean(single), row => row.child(
      pillButton(t, `${key}-project`, `Discuss in project: ${projectName(ctx, pid)}`, (_e, cx) => ctx.previewDiscuss("project", pid, cx), { disabled })))
    .child(pillButton(t, `${key}-clear`, "Clear", (_e, cx) => {
      ctx.pinnedTasks.clear();
      ctx.selectedTasks.clear();
      ctx.clearDiscuss(cx);
    })));
}

function renderTaskRow(ctx, t, m, rec, rowNum) {
  const id = String(rec.id ?? `task-${rowNum}`);
  const title = String(rec?.data?.title ?? rec?.title ?? id);
  const priority = taskPriority(rec);
  const state = taskState(rec);
  const due = rec?.data?.due ? String(rec.data.due) : null;
  const blockerNote = rec?.data?.blocker_note ? String(rec.data.blocker_note) : null;
  const unmetCount = Array.isArray(rec?.unmet) ? rec.unmet.length : (Array.isArray(rec?.data?.blocked_by) ? rec.data.blocked_by.length : 0);
  const isClosed = state === "completed" || state === "cancelled";
  const key = JSON.stringify([rec.project_id, id]);
  const selected = ctx.selectedTasks.has(key);
  const editing = ctx.editingTaskId === id && ctx.taskDraft.project_id === rec.project_id;
  const readOnly = !ctx.client.isConnected();
  const tone = state === "blocked" ? t.blocked : state === "completed" ? t.done : state === "in_progress" ? t.working : t.muted;
  const sym = state === "blocked" ? "▲" : state === "completed" ? "✓" : state === "in_progress" ? "●" : state === "cancelled" ? "✕" : "○";

  return v_flex().id(`task-wrap-${key}`).gap(6)
    .child(v_flex().id(`task-row-${key}`).px(10).py(6).gap(3).rounded(7)
      .bg(selected ? t.selected : t.raised).border_1().border_color(state === "blocked" ? t.blocked : selected ? t.accent : t.border)
      .cursor_pointer().hover(s => s.bg(selected ? t.selected : t.hover))
      .on_click((_e, cx) => ctx.openDetail("task", rec, cx, { row: rowNum }))
      .child(h_flex().gap(6).items_center().flex_wrap()
        .child(checkBox(t, `task-check-${key}`, selected, (_e, cx) => ctx.toggleSelect(rec, rowNum, cx)))
        .child(div().w(24).text_size(textSize(11)).text_color(t.dim).child(`#${rowNum}`))
        .child(div().px(5).rounded(4).bg(t.surface).text_size(textSize(11)).font_semibold().text_color(t.accent).child(`P${priority}`))
        .child(div().flex_1().min_w(0).text_size(textSize(m.text)).font_medium().text_color(t.foreground).child(title)))
      .child(div().pl(32).text_size(textSize(11)).text_color(t.muted).child(taskDates(rec)))
      .child(h_flex().pl(32).gap(6).items_center().flex_wrap()
        .child(div().text_size(textSize(11)).text_color(t.muted).child(affiliation(ctx, rec)))
        .when(Boolean(due), el => el.child(div().px(5).rounded(4).bg(t.surface).text_size(textSize(10.5)).text_color(t.muted).child(`due ${due}`)))
        .child(div().text_size(textSize(11)).text_color(tone).child(`${sym} ${stateLabel(state)}`))
        .when(state === "open", el => el.child(pillButton(t, `task-start-${key}`, "Start",
          (_e, cx) => ctx.quickTaskState(rec, "in_progress", cx), { disabled: readOnly })))
        .when(state === "in_progress", el => el.child(pillButton(t, `task-done-${key}`, "Complete",
          (_e, cx) => ctx.quickTaskState(rec, "completed", cx), { disabled: readOnly })))
        .when(isClosed, el => el.child(pillButton(t, `task-reopen-${key}`, "Reopen",
          (_e, cx) => ctx.reopenTask(rec, cx), { disabled: readOnly })))
        .when(!isClosed, el => el.child(pillButton(t, `task-focus-${key}`, "Focus",
          (_e, cx) => ctx.pinFocusTask(rec, cx), { disabled: readOnly })))
        .child(pillButton(t, `task-hist-${key}`, "History",
          (_e, cx) => ctx.inspectRecordHistory(rec.project_id, "task", rec.id, cx), { disabled: readOnly }))
        .child(pillButton(t, `task-edit-${key}`, editing ? "Close" : "Edit", (_e, cx) => ctx.toggleEditTask(rec, cx))))
      .when(Boolean(blockerNote) || unmetCount > 0, el => el.child(
        div().pl(32).text_size(textSize(11)).text_color(t.blocked).truncate().child(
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
      .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child(`${rec.revision ? "Edit" : "New"} task · ${projectName(ctx, rec.project_id)}`))
      .when(readOnly, el => el.child(statusBadge(t, "disconnected", "READ-ONLY OFFLINE"))))
    .child(Input.new(ctx.taskTitleInput).h(textSize(32)).px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(textSize(m.text)).text_color(t.foreground))
    .child(h_flex().gap(8).items_center()
      .child(div().text_size(textSize(11)).text_color(t.dim).child("Due (YYYY-MM-DD):"))
      .child(Input.new(ctx.taskDueInput).h(textSize(28)).w(150).px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(textSize(11.5)).text_color(t.foreground))
      .child(div().text_size(textSize(11)).text_color(t.dim).child("Blocker note:"))
      .child(Input.new(ctx.taskBlockerInput).h(textSize(28)).flex_1().px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(textSize(11.5)).text_color(t.foreground)))
    .child(h_flex().gap(6).items_center()
      .child(div().text_size(textSize(11)).text_color(t.dim).child("Priority:"))
      .children(PRIORITIES.map(p =>
        pillButton(t, `prio-${rec.id}-${p}`, `P${p}`, (_e, cx) => ctx.setDraftField("priority", p, cx), { primary: ctx.taskDraft.priority === p })
      )))
    .child(h_flex().gap(6).flex_wrap().items_center()
      .child(div().text_size(textSize(11)).text_color(t.dim).child("State:"))
      .children(TASK_STATES.map(st =>
        pillButton(t, `state-${rec.id}-${st.value}`, st.label, (_e, cx) => ctx.setDraftField("state", st.value, cx), { primary: ctx.taskDraft.state === st.value })
      )))
    .when(siblingTasks.length > 0, el => el.child(
      h_flex().gap(5).flex_wrap().items_center()
        .child(div().text_size(textSize(11)).text_color(t.dim).child("Blocked by:"))
        .children(siblingTasks.slice(0, 6).map(other => {
          const active = blockedBy.has(other.id);
          return pillButton(t, `dep-${rec.id}-${other.id}`, String(other.data?.title ?? other.id), (_e, cx) => ctx.toggleDraftBlocker(other.id, cx), { primary: active });
        }))
    ))
    .child(h_flex().gap(8).justify_end().flex_wrap()
      .child(pillButton(t, "task-cancel", "Cancel", (_e, cx) => ctx.closeTaskEditor(cx)))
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
  const projects = projectRows(ctx, snap.projects);
  const allTasks = projectRows(ctx, snap.tasks);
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

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Projects & Tasks",
      `${projects.length} ${projects.length === 1 ? "project" : "projects"} · ${filteredTasks.length} matching (${allTasks.length} total tasks)`,
      ctx.fixedProject ? null : pillButton(t, "proj-new-project", ctx.creatingProject ? "Cancel project" : "+ New project",
        (_e, cx) => ctx.toggleNewProject(cx), { disabled: readOnly })
    ))
    .child(taskActions(ctx, t, "projects"))
    .when(ctx.creatingProject && Boolean(ctx.projectTitleInput), el => el.child(
      v_flex().p(m.pad).gap(8).rounded(7).bg(t.surface).border_1().border_color(t.accent)
        .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child("NEW PROJECT (LOCAL FIRST)"))
        .child(h_flex().gap(8).items_center()
          .child(div().text_size(textSize(11)).text_color(t.dim).child("Title:"))
          .child(Input.new(ctx.projectTitleInput).h(textSize(28)).flex_1().px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(textSize(m.text)).text_color(t.foreground))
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
    .when(Boolean(ctx.selectedProjectId) && !ctx.creatingTask && !ctx.editingTaskId, el => el.child(
      h_flex().gap(5).items_center()
        .child(Input.new(ctx.taskTitleInput).h(textSize(30)).flex_1().min_w(0).px(8).rounded(6).border_1().border_color(t.input).bg(t.surface).text_size(textSize(m.text)).text_color(t.foreground))
        .child(pillButton(t, "task-quick-add", "+ Add", (_e, cx) => ctx.quickAddTask(cx),
          { primary: true, disabled: readOnly || ctx.savingTask || !ctx.taskDraft.title.trim() }))
        .child(pillButton(t, "task-details", "Details", (_e, cx) => ctx.startNewTask(cx), { disabled: readOnly || ctx.savingTask }))
    ))
    .child(h_flex().gap(6).flex_wrap().items_center()
      .child(div().text_size(textSize(11)).text_color(t.dim).child("Show:"))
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
        .child(div().text_size(textSize(11)).text_color(t.dim).child("Filter:"))
        .child(Input.new(ctx.projectTaskQueryInput).h(textSize(26)).w(200).px(8).rounded(6).border_1().border_color(t.input).bg(t.surface).text_size(textSize(11.5)).text_color(t.foreground))
        .when(Boolean(taskQuery), elC => elC.child(pillButton(t, "proj-q-clear", "Clear", (_e, cx) => ctx.clearProjectTaskQuery(cx))))))
    .when(ctx.creatingTask && ctx.taskDraft.project_id === ctx.selectedProjectId, el => el.child(
      renderTaskEditor(ctx, t, m, { id: ctx.taskDraft.id || "new-task", project_id: ctx.selectedProjectId, revision: null, data: ctx.taskDraft })
    ))
    .when(Boolean(taskPagerTop), elP => elP.child(taskPagerTop))
    .child(v_flex().gap(m.gap)
      .when(taskPg.items.length === 0, el => el.child(div().p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border).text_size(textSize(m.text)).text_color(t.dim).child("No tasks for this filter.")))
      .children(taskPg.items.map((rec, idx) => renderTaskRow(ctx, t, m, rec, taskPg.start + idx + 1))))
    .when(Boolean(taskPagerBot), elP => elP.child(taskPagerBot));
}

// ---------------------------------------------------------------------------
// 5. Project knowledge and inventory
// ---------------------------------------------------------------------------

function projectRows(ctx, value) {
  const rows = normalizeItems(value);
  return ctx.fixedProject || ctx.showArchived || !ctx.archivedIds.size ? rows : rows.filter(row => !ctx.archivedIds.has(row.project_id ?? row.id));
}

function projectTitle(p) {
  const title = p.data?.title || p.data?.name || p.name || "Unnamed project";
  return p.data?.state === "archived" ? `${title} (Archived)` : String(title);
}

export function projectName(ctx, pid) {
  const project = normalizeItems(ctx.snapshot?.projects).find(p => (p.id ?? p.project_id) === pid);
  return project ? projectTitle(project) : "Project unavailable";
}

function affiliation(ctx, record, fallback = "Unassigned") {
  const ids = new Set();
  for (const row of [record, record?.data]) {
    if (!row) continue;
    if (row.project_id) ids.add(row.project_id);
    for (const list of [row.project_ids, row.additional_projects]) {
      if (Array.isArray(list)) for (const id of list) if (typeof id === "string" && id) ids.add(id);
    }
  }
  const labels = [];
  for (const id of ids) {
    if (ctx.fixedProject && id !== ctx.fixedProject) continue;
    if (!ctx.fixedProject && !ctx.showArchived && ctx.archivedIds?.has(id)) labels.push("Archived project");
    else if (id === "inbox") labels.push("Unassigned");
    else if (id === "nexus:vault") labels.push("Global Vault");
    else if (id.startsWith("nexus:")) labels.push("Global");
    else labels.push(projectName(ctx, id));
  }
  return labels.join(", ") || fallback;
}

function workspacePath(w) {
  return `${w.machine_name || "Machine unknown"} · ${w.path}`;
}

export function renderProjectPicker(ctx, t, m, activity) {
  const inbox = ctx.picker === "inbox";
  const pid = inbox ? ctx.inboxTargetProjectId : ctx.selectedProjectId;
  const global = !ctx.fixedProject && !["projects", "knowledge", "inventory"].includes(activity);
  const label = pid ? projectName(ctx, pid) : inbox ? "No target" : "All projects";
  const workspaces = normalizeItems(ctx.snapshot?.workspaces);
  const paths = id => workspaces.filter(w => w.project_id === id)
    .map(workspacePath).join("  /  ");
  const location = pid && paths(pid);
  const bar = v_flex().flex_none().gap(4).px(m.pad).py(6).bg(t.surface).border_b(1).border_color(t.border)
    .child(h_flex().gap(6).items_center()
      .child(div().flex_1().min_w(0).truncate().text_size(textSize(m.text)).font_semibold().text_color(t.accent)
        .when(!ctx.fixedProject, el => el.id("project-picker").cursor_pointer()
          .on_click((_e, cx) => ctx.togglePicker(inbox ? "inbox" : "scope", cx)))
        .child(`${inbox ? "Inbox target: " : ""}${label}${ctx.fixedProject ? "" : " ▾"}`))
      .when(Boolean(pid) && !inbox, el => el.child(pillButton(t, "project-detail", "Details", (_e, cx) => {
        const project = ctx.snapshot?.projects.find(p => p.id === pid);
        if (project) ctx.openDetail("project", project, cx);
      }, { disabled: !ctx.client.isConnected() })))
      .when(!ctx.fixedProject && !inbox, el => el.child(pillButton(t, "scope-pin",
        ctx.scopePinned ? "Unpin" : "Pin", (_e, cx) => ctx.toggleScopePin(cx),
        { primary: ctx.scopePinned, hint: "Keep this scope when switching terminals" })))
      .when(Boolean(ctx.picker), el => el.child(pillButton(t, "picker-close", "Close", (_e, cx) => ctx.togglePicker(ctx.picker, cx)))))
    .child(div().text_size(textSize(11)).text_color(t.muted).truncate().child([
      global ? "Global view" : "", inbox ? "Association only" : ctx.fixedProject ? "Project only" : ctx.scopePinned ? "Pinned" : ctx.scopeNote,
      location || "",
    ].filter(Boolean).join(" · ")));
  if (!ctx.picker) return bar;
  const query = ctx.projectFilter.trim().toLowerCase();
  const projects = projectRows(ctx, ctx.snapshot?.projects).filter(p =>
    !query || `${projectTitle(p)} ${paths(p.id)}`.toLowerCase().includes(query));
  return bar
    .child(Input.new(ctx.projectFilterInput).h(textSize(28)).px(7).rounded(5).bg(t.background).text_size(textSize(m.text)).text_color(t.foreground))
    .child(div().flex_none().relative().h(Math.max(32, Math.min(240, (ctx.panelHeight || 600) - 166,
      projects.length * 48 + (query ? 0 : 32))))
      .child(v_flex().id("project-choices").absolute().inset_0().overflow_y_scroll().track_scroll(ctx.projectScroll).gap(3)
      .when(!query, el => el.child(pillButton(t, "scope-all", inbox ? "Clear target" : "All projects",
        (_e, cx) => ctx.selectProject(null, cx), { primary: !pid }).flex_none()))
      .children(projects.map(p => {
        const path = paths(p.id);
        return v_flex().id(`choose-${p.id}`).flex_none().min_h(32).px(7).py(5).rounded(6)
          .bg(p.id === pid ? t.selected : t.raised).cursor_pointer().hover(s => s.bg(t.hover))
          .on_click((_e, cx) => ctx.selectProject(p.id, cx))
          .child(div().text_size(textSize(m.text)).text_color(t.foreground).child(projectTitle(p)))
          .when(Boolean(path), el => el.child(div().truncate().tooltip(path).text_size(textSize(11)).text_color(t.muted).child(path)));
      }))
      .when(!projects.length, el => el.child(div().flex_none().text_size(textSize(11)).text_color(t.dim).child("No matching projects."))))
      .child(Scrollbar.vertical("project-choices").absolute().inset_0()));
}

// The detail viewport owns its own scroll and never borrows the list's checked targets.
export function renderDetail(ctx, t, m, detail) {
  const { kind, record: r, extra } = detail;
  if (extra.render) return extra.render(ctx, t, m, detail);
  const data = r.data || r;
  const title = extra.title || data.title || data.name || data.label || data.subject || data.machine_name ||
    data.alias || data.area || data.summary || formatHumanValue(kind);
  const body = v_flex().w_full().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).text_size(textSize(m.text)).text_color(t.foreground)
    .child(div().text_size(textSize(m.head)).font_semibold().child(String(title)));
  if (detail.pending) return body.child(div().child("Loading details…"));
  if (detail.error) return body.child(div().text_color(t.blocked).child(detail.error));
  if (["inbox", "event", "calendarConflict", "calendarSource"].includes(kind)) {
    return body.child(renderCommunicationDetail(ctx, t, m, detail));
  }
  if (["inventoryGlobal", "inventory", "location", "asset", "syncRule", "worker", "agent"].includes(kind)) {
    return body.child(renderResourceDetail(ctx, t, m, detail));
  }

  const actions = h_flex().gap(6).items_center().flex_wrap();
  const content = v_flex().gap(m.gap);
  const finish = () => body.child(actions).child(content);
  const action = (id, label, fn, disabled = false) => actions.child(
    pillButton(t, `detail-${id}`, label, (_e, cx) => fn(cx), { disabled }));
  const line = (text, color = t.foreground) => content.child(div().text_color(color).child(text));
  const fields = (obj, keys) => {
    for (const key of keys) {
      const value = obj?.[key];
      if (value == null || value === "" || (Array.isArray(value) && !value.length)) continue;
      line(`${formatHumanValue(key)}: ${typeof value === "string" ? value : formatHumanValue(value)}`);
    }
  };
  const system = ["machine", "peer", "integrity", "service", "capability", "notice", "job", "exception", "effect"].includes(kind);
  body.child(div().text_color(t.accent).child(affiliation(ctx, extra.target || r, system ? "Global" : "Unassigned")));
  if (kind === "change") {
    line(revisionDate(r), t.muted);
    fields(r, ["kind", "sequence", "operation"]);
    if (detail.current) {
      const current = detail.current;
      line(`Current record · ${current.data.title || r.kind} · not the historical version`, t.muted);
      fields(current.data, ["state", "status", "priority", "description", "body", "note", "due", "path"]);
      action("current", "Open current record", cx => ctx.openDetail(r.kind, current, cx));
      action("history", "History", cx => ctx.inspectRecordHistory(r.project_id, r.kind, r.id, cx));
    } else {
      line("This activity entry identifies a change; no record body is available here.", t.muted);
      if (r.kind?.startsWith("inventory.")) action("inventory", "Open Inventory", cx => ctx.setActivity("inventory", cx, true));
    }
    return finish();
  }
  if (kind === "machine" || kind === "peer") {
    line(resourceDevice(ctx, r.device_id), t.accent);
    fields(r, ["local", "revoked", "next_action"]);
    if (kind === "machine") {
      content.child(machineHealth(ctx, t, m, detail.health, detail.diagnose));
      action("diagnose", "Diagnose", cx => ctx.diagnoseMachine(r.device_id, cx));
    } else {
      const route = r.route;
      if (hasRouteIssue(r)) {
        const issue = routeIssue(ctx, r);
        line(`${issue.label} · ${issue.remedy}`, t.blocked);
      }
      line(`Last verified: ${formatTimestamp(route?.last_verified)}`);
      if (route?.next_attempt) line(`Next attempt: ${formatTimestamp(route.next_attempt)}`);
      fields(route, ["transport", "route", "enabled", "verified", "sent", "remaining", "complete", "failures", "error"]);
      if (ctx.currentActivity() !== "machines") action("transport", "Machines & Transport", cx => {
        ctx.selectedMachineId = r.device_id;
        ctx.machineHealth = ctx.machineDiagnose = null;
        ctx.setActivity("machines", cx, true);
      });
      const machine = ctx.machineList?.find(d => d.device_id === r.device_id);
      if (machine) action("machine", "Machine health", cx => ctx.openDetail("machine", machine, cx));
    }
    action("refresh", "Refresh machines", cx => { ctx.closeDetail(cx); ctx.loadMachinesAndTransport(cx); });
    return finish();
  }
  if (system) {
    fields(data, ["state", "status", "message", "description", "operation", "action_type", "workflow_id", "schedule",
      "trigger", "enabled", "last_run", "next_run", "checked", "through_sequence", "last_verified", "next_check",
      "cause", "error", "reason", "owner_action", "next_action", "next_automatic_attempt"]);
    if (kind === "notice") action("area", `Open ${r.area}`, cx => {
      ctx.setActivity(r.area === "PLAN" ? "today" : r.area.toLowerCase(), cx, true);
    });
    if (["job", "exception", "effect"].includes(kind)) line("Observation only. Review the recorded outcome before any retry.", t.muted);
    else if (kind === "capability") line("Enabled in the connected runtime. This is not a provider health check.", t.muted);
    return finish();
  }

  const pid = r.project_id;
  const history = ["task", "knowledge", "project", "workspace", "focus"].includes(kind);
  if (history && r.id && pid) action("history", "History", cx => ctx.inspectRecordHistory(pid, kind, r.id, cx));
  if (history && kind !== "workspace" && r.revision && pid) {
    if (!ctx.fixedProject) action("nexus", "Discuss in Nexus", cx => ctx.discussItem(detail, cx));
    if (ctx._visible(pid)) action("project", `Discuss in project: ${projectName(ctx, pid)}`, cx => ctx.discussItem(detail, cx, "project"));
  }
  if (kind === "project" || kind === "knowledge") {
    if (kind === "knowledge") line(revisionDate(r), t.muted);
    const go = (activity, cx) => {
      if (ctx.selectedProjectId !== pid) ctx.selectProject(pid, cx);
      ctx.setActivity(activity, cx, true);
    };
    if (kind === "project") {
      for (const w of normalizeItems(ctx.snapshot?.workspaces).filter(w => w.project_id === pid)) line(workspacePath(w));
      action("tasks", "Projects & Tasks", cx => go("projects", cx));
      action("notes", "Knowledge", cx => go("knowledge", cx));
      action("inventory", "Inventory", cx => go("inventory", cx));
    }
    action("propose", "Propose knowledge", cx => {
      go("knowledge", cx);
      if (!ctx.creatingKnowledge) ctx.toggleNewKnowledge(cx);
    });
  }
  if (kind === "revision") {
    line(`Revision ${r.revision}`, t.muted);
    line(revisionDate(r), t.muted);
    if (extra.before) action("undo", "Preview Undo", cx => ctx.previewUndo(extra.target, extra.before, r, cx));
  }
  if (kind === "task") {
    const editing = ctx.editingTaskId === r.id && ctx.taskDraft.project_id === pid;
    const state = taskState(r);
    const closed = state === "completed" || state === "cancelled";
    const pin = ctx.focusItems?.find(f => f.project_id === pid && f.data?.task === r.id && f.data.active !== false);
    if (closed) action("reopen", "Reopen", cx => ctx.reopenTask(r, cx), editing);
    else {
      if (state === "open") action("start", "Start", cx => ctx.quickTaskState(r, "in_progress", cx), editing);
      if (state === "in_progress") action("complete", "Complete", cx => ctx.quickTaskState(r, "completed", cx), editing);
      if (!pin) action("pin", "Focus", cx => ctx.pinFocusTask(r, cx));
    }
    if (pin) action("unpin", "Unpin", cx => ctx.unpinFocusTask(pin, cx));
    if (editing) content.child(renderTaskEditor(ctx, t, m, r));
    else action("edit", "Edit", cx => ctx.toggleEditTask(r, cx));
    if (state !== data.state) line(`Effective state: ${stateLabel(state)}`, t.blocked);
    line(taskDates(r), t.muted);
    if (r.progress?.total) fields(r, ["progress"]);
    for (const [project_id, id] of r.unlocks || []) {
      const next = resourceTask(ctx, project_id, id);
      if (next) line(`Unlocks: ${next.data.title} · ${affiliation(ctx, next)}`);
    }
  }
  if (kind === "focus" && data.active !== false) action("unpin", "Unpin", cx => ctx.unpinFocusTask(r, cx));
  fields(data, ["state", "status", "priority", "owner", "person", "due", "start", "end", "local_start", "local_end",
    "category", "reason", "rationale", "window", "estimated_minutes", "description", "summary", "body", "note", "notes",
    "brief", "purpose", "blocker_note", "follow_up", "criteria", "checklist", "requirements", "requires_signoff", "signoff", "source", "path"]);
  if (kind !== "task" && kind !== "revision" && data.updated_at) line(`Updated ${formatTimestamp(data.updated_at)}`);
  const refs = kind === "task" ? data.blocked_by : [data.task_id || data.task].filter(Boolean);
  if (Array.isArray(refs)) refs.forEach((ref, i) => {
    const task = resourceTask(ctx, pid, ref);
    const label = kind === "task" ? "Prerequisite" : "Task";
    if (!task) line(`${label} not visible in this snapshot.`, t.muted);
    else content.child(inspectable(div().id(`related-${i}`).p(8).rounded(6).bg(t.raised).text_color(t.accent)
      .child(`${label}: ${task.data.title} · ${affiliation(ctx, task)} · ${stateLabel(taskState(task))}`), ctx, "task", task));
  });
  return finish();
}

function currentProjectView(ctx, activity) {
  const view = ctx.projectView;
  if (!ctx.client.isConnected()) return { error: "Reconnect to refresh this view." };
  return view?.activity === activity && view.pid === ctx.selectedProjectId && view.session === ctx.client.sessionId
    ? view : { loading: true };
}

export function renderKnowledgeView(ctx, t, m) {
  const pid = ctx.selectedProjectId;
  const view = currentProjectView(ctx, "knowledge");
  const readOnly = !ctx.client.isConnected();
  const editing = ctx.creatingKnowledge && ctx.knowledgeDraft.project_id === pid;
  const knowledgeItems = view.items || [];
  const knowPg = paginateSlice(knowledgeItems, ctx.knowPage || 1, 25);
  const knowPager = renderPager(t, "know-rec-pg", knowPg, (p, cx) => { ctx.knowPage = p; cx.notify(); }, "records");
  let panel = v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(t, m, "Knowledge", "Project notes and proposals",
      h_flex().gap(6)
        .child(pillButton(t, "know-new-toggle", editing ? "Cancel note" : "+ Propose knowledge", (_e, cx) => ctx.toggleNewKnowledge(cx), {
          disabled: readOnly || !pid || ctx.savingKnowledge || (ctx.creatingKnowledge && !editing),
        }))
        .child(pillButton(t, "know-reload", "Refresh", (_e, cx) => ctx.refreshSnapshot(cx), { disabled: readOnly }))))
    .when(!pid, el => el.child(div().text_size(textSize(m.text)).text_color(t.muted).child("Choose a project above to see its knowledge.")));
  if (!pid) return panel;
  panel = panel
    .when(Boolean(ctx.knowledgeQueryInput), el => el.child(
      h_flex().gap(6).items_center()
        .child(Input.new(ctx.knowledgeQueryInput).h(textSize(30)).flex_1().px(8).rounded(6).border_1().border_color(t.input).bg(t.surface).text_size(textSize(m.text)).text_color(t.foreground))
        .child(pillButton(t, "know-search-btn", "Search", (_e, cx) => ctx.runKnowledgeSearch(cx), {
          primary: true,
          disabled: readOnly,
        }))
        .when(Boolean(ctx.knowledgeQuery), el2 => el2.child(
          pillButton(t, "know-search-clear", "Clear", (_e, cx) => ctx.clearKnowledgeSearch(cx))
        ))
    ))
    .when(editing, el => el.child(
      v_flex().p(m.pad).gap(8).rounded(8).bg(t.surface).border_1().border_color(t.accent)
        .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child(`Propose knowledge for ${projectName(ctx, pid)}`))
        .child(Input.new(ctx.knowledgeTitleInput).h(textSize(28)).px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(textSize(m.text)).text_color(t.foreground))
        .child(Input.new(ctx.knowledgeBodyInput).h(textSize(32)).px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(textSize(11.5)).text_color(t.foreground))
        .child(h_flex().justify_end().gap(6)
          .child(pillButton(t, "know-save-btn", "Save proposal", (_e, cx) => ctx.saveKnowledgeProposal(cx), {
            primary: true,
            disabled: readOnly || ctx.savingKnowledge || !String(ctx.knowledgeDraft?.title || "").trim() || !String(ctx.knowledgeDraft?.body || "").trim(),
          })))
    ));
  if (view.error || view.loading) return panel.child(div().text_size(textSize(m.text))
    .text_color(view.error ? t.blocked : t.dim).child(view.error || "Loading knowledge…"));
  return panel.child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.muted).child(
        view.query ? `Matches for “${view.query}” (${knowledgeItems.length})` : `Knowledge records (${knowledgeItems.length})`))
      .when(knowledgeItems.length === 0, el => el.child(
        div().text_size(textSize(11.5)).text_color(t.dim).child("No knowledge records loaded for this query/filter.")
      ))
      .children(knowPg.items.map((k, i) => {
        const kid = String(k.id ?? `k-${knowPg.start + i}`);
        const status = String(k.data?.status ?? "proposed");
        return inspectable(v_flex().id(`krec-${kid}`), ctx, "knowledge", k)
          .px(8).py(6).gap(3).rounded(6).bg(t.raised).border_1().border_color(t.border)
          .child(div().text_size(textSize(11)).text_color(t.muted).child(affiliation(ctx, k)))
          .child(h_flex().gap(8).items_center()
            .child(div().flex_1().min_w(0).truncate().text_size(textSize(m.text)).font_medium().text_color(t.foreground).child(String(k.data?.title ?? kid)))
            .child(statusBadge(t, status === "accepted" ? "verified" : "held", status.toUpperCase()))
            .child(pillButton(t, `krec-hist-${kid}`, "History", (_e, cx) => ctx.inspectRecordHistory(k.project_id, "knowledge", kid, cx), { disabled: readOnly })))
          .child(div().max_w_full().text_size(textSize(11)).text_color(t.muted).child(revisionDate(k)))
          .when(Boolean(k.data?.body), el2 => el2.child(
            div().text_size(textSize(11)).text_color(t.dim).truncate().child(String(k.data.body))
          ));
      }))
      .when(Boolean(knowPager), elP => elP.child(knowPager)));
}

function resourceDevice(ctx, id) {
  const device = id && ctx.machineList?.find(machine => machine.device_id === id);
  return device?.machine_name || device?.alias ||
    (id && ctx.snapshot?.workspaces?.find(w => w.device_id === id)?.machine_name) || "Machine unknown";
}

function resourceList(ctx, t, m, title, items, pageKey, prefix, empty, row) {
  const pg = paginateSlice(items, ctx[pageKey], 25);
  const pager = renderPager(t, prefix, pg, (page, cx) => { ctx[pageKey] = page; cx.notify(); });
  return v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
    .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.muted).child(`${title} (${pg.total})`))
    .when(!pg.total, el => el.child(div().text_size(textSize(m.text)).text_color(t.muted).child(empty)))
    .children(pg.items.map((item, i) => row(item, pg.start + i)))
    .when(Boolean(pager), el => el.child(pager));
}

function resourceRow(ctx, t, m, kind, record, id, title, where, status, color) {
  return inspectable(v_flex().id(id).px(8).py(6).gap(3).rounded(6).bg(t.raised)
    .child(h_flex().items_center().gap(6)
      .child(div().flex_1().min_w(0).truncate().text_size(textSize(m.text)).font_medium().text_color(t.foreground).child(title))
      .child(div().text_size(textSize(11)).text_color(color).child(status)))
    .child(div().text_size(textSize(11.5)).text_color(t.accent).truncate().child(affiliation(ctx, record)))
    .child(div().text_size(textSize(11)).text_color(t.muted).truncate().child(where)), ctx, kind, record);
}

function inventoryIssues(summary) {
  const labels = [];
  for (const [key, value] of Object.entries(summary)) {
    const count = Array.isArray(value) ? value.length : value;
    if (count) labels.push(`${key === "conflicting" ? "Unresolved sync conflicts" : formatHumanValue(key)}: ${count}`);
  }
  return labels.join(" · ");
}

function inventoryPath(path) {
  // Show where an external reference points, not URI credentials or signed query parameters.
  return path?.includes("://") ? path.split(/[?#]/, 1)[0].replace(/:\/\/[^/]*@/, "://") : path;
}

export function renderInventoryView(ctx, t, m) {
  const view = currentProjectView(ctx, "inventory");
  let panel = v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(t, m, "Inventory", "Recorded assets and protection",
      pillButton(t, "inventory-refresh", "Refresh", (_e, cx) => ctx.refreshSnapshot(cx), { disabled: !ctx.client.isConnected() })))
    .when(!ctx.selectedProjectId, el => el.child(div().text_size(textSize(m.text)).text_color(t.muted).child("Choose a project above for its inventory.")));
  if (view.error || view.loading) return panel.child(div().text_size(textSize(m.text))
    .text_color(view.error ? t.blocked : t.dim).child(view.error || "Loading inventory…"));
  const inv = view.inventory;
  const global = view.global;
  if (inv) {
    const coverage = inv.coverage.status;
    const empty = coverage === "not_inventoried";
    const issues = inventoryIssues(inv.health.categories);
    panel = panel.child(inspectable(v_flex().id("inv-summary").gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.accent)
      .child(h_flex().justify_between().items_center()
        .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child(`Inventory · ${projectName(ctx, inv.project_id)}`))
        .child(statusBadge(t, empty ? "stopped" : coverage === "complete" ? "verified" : "partial",
          empty ? "Not inventoried" : `Coverage: ${coverage}`)))
      .child(div().text_size(textSize(11.5)).text_color(t.muted).child(
        `${inv.locations.length} locations · ${inv.assets.length} assets · ${inv.sync_rules.length} sync rules · ${inv.health.total_issues} issues`))
      .when(Boolean(issues), el => el.child(div().text_size(textSize(11.5)).text_color(t.blocked).child(issues)))
      .when(empty, el => el.child(div().text_size(textSize(m.text)).text_color(t.muted).child(
        "Register a location or record an asset to begin. Binding a workspace does not inventory its files."))), ctx, "inventory", inv));
    if (!empty) {
      panel = panel.child(resourceList(ctx, t, m, "ASSETS", inv.assets, "invPage", "inv-pg",
        "No assets recorded. Check location access and record the files to track.", a => {
          const copies = a.locations;
          const first = copies.find(l => l.location_id === a.authoritative_location_id) ?? copies[0];
          const where = first ? `${resourceDevice(ctx, first.machine_id)}${copies.length > 1 ? ` · ${copies.length} locations` : ""}` : "No location recorded";
          return resourceRow(ctx, t, m, "asset", a, `inv-asset-${a.asset_id}`, `${a.name} (${a.asset_type})`,
            `${a.availability} · ${where}`, a.policy?.excluded ? "Excluded" : formatHumanValue(a.protection_status),
            a.policy?.excluded ? t.dim : a.independently_backed_up ? t.done : t.blocked);
        }))
        .child(resourceList(view, t, m, "LOCATIONS", inv.locations, "locationPage", "inv-loc-pg",
          "No locations registered. Check the storage references on each asset.", l =>
            resourceRow(ctx, t, m, "location", l, `inv-location-${l.location_id}`, inventoryPath(l.path_or_uri),
              `${formatHumanValue(l.location_type)} · ${resourceDevice(ctx, l.machine_id)}`, l.availability || "Not checked",
              l.availability === "inaccessible" ? t.blocked : l.availability === "available" ? t.done : t.muted)));
    }
    if (inv.sync_rules.length) {
      panel = panel.child(resourceList(view, t, m, "SYNC RULES", inv.sync_rules, "rulePage", "inv-rule-pg", "", rule =>
        resourceRow(ctx, t, m, "syncRule", rule, `inv-rule-${rule.rule_id}`,
          inv.assets.find(a => a.asset_id === rule.asset_id)?.name || rule.asset_id,
          `${resourceDevice(ctx, rule.source_device_id)} ${rule.direction === "bidirectional" ? "↔" : "→"} ${resourceDevice(ctx, rule.target_device_id)}`,
          formatHumanValue(rule.direction), t.muted)));
    }
  }
  if (!global) return panel;
  const issues = inventoryIssues(global.health_summary);
  return panel.child(inspectable(v_flex().id("inv-global").gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
    .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.muted).child("GLOBAL INVENTORY & PROTECTION"))
    .child(div().text_size(textSize(11.5)).text_color(t.foreground).child(
      `${global.inventoried_project_count} of ${global.project_count} projects inventoried · ${global.unique_asset_count} unique assets · ${global.shared_asset_ids.length} shared`))
    .child(div().text_size(textSize(11.5)).text_color(t.muted).child(
      `Managed: ${formatBytes(global.storage_consumption.managed_bytes)} · External references: ${formatBytes(global.storage_consumption.referenced_external_bytes)}`))
    .child(div().text_size(textSize(11.5)).text_color(issues ? t.blocked : t.muted).child(issues || "No inventory issues reported.")),
    ctx, "inventoryGlobal", global));
}

// ---------------------------------------------------------------------------
// 6. Workforce
// ---------------------------------------------------------------------------

function resourceTask(ctx, project, ref) {
  const pid = typeof ref === "string" ? project : ref?.project_id;
  const id = typeof ref === "string" ? ref : ref?.id;
  if (!pid || !id || (ctx.fixedProject ? pid !== ctx.fixedProject : !ctx.showArchived && ctx.archivedIds.has(pid))) return;
  return normalizeItems(ctx.snapshot?.tasks).find(task => task.project_id === pid && task.id === id);
}

function agentName(agent) {
  return [agent.pane_name, agent.app || agent.program?.name].filter(Boolean).join(" · ") || agent.address;
}

export function renderWorkforceView(ctx, t, m, liveAgents) {
  const workers = projectRows(ctx, ctx.snapshot?.workers);
  let running = 0, blocked = 0, delivered = 0;
  for (const w of workers) {
    const state = w.data.state;
    if (state === "running") running++;
    if (state === "blocked" || state === "intervention") blocked++;
    if (state === "delivered") delivered++;
  }
  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(t, m, "Workforce & Sessions", "Global",
      pillButton(t, "workforce-refresh", "Refresh", (_e, cx) => ctx.refreshSnapshot(cx), { disabled: !ctx.client.isConnected() })))
    .child(div().text_size(textSize(m.text)).text_color(blocked ? t.blocked : t.muted).child(
      `Assignments: ${running} running · ${blocked} need attention · ${delivered} awaiting review`))
    .child(resourceList(ctx, t, m, "RUNTIME WORKERS", workers, "workforcePage", "wrk-pg",
      "No assignments reported. Workers appear when Fleet binds them to project tasks.", (w, i) => {
        const d = w.data;
        const task = resourceTask(ctx, w.project_id, d.task_id);
        const title = task?.data.title || d.name || d.task_id || w.id;
        return resourceRow(ctx, t, m, "worker", w, `wrk-${i}`, title,
          `${d.harness} · ${d.model} · ${resourceDevice(ctx, d.device)} · ${d.pin.terminal}`,
          d.state.toUpperCase(), d.state === "blocked" || d.state === "intervention" ? t.blocked :
            d.state === "running" ? t.working : d.state === "delivered" ? t.accent : t.muted);
      }))
    .child(resourceList(ctx, t, m, "HERDR AGENTS (NATIVE TERMINALS)", liveAgents, "agentPage", "hagent-pg",
      "No Herdr agents reporting status. Open a terminal with an agent that reports its activity.", a =>
        resourceRow(ctx, t, m, "agent", a, `hagent-${a.address}`, agentName(a),
          `${a.address} · ${a.space_name} / ${a.tab_name}`, a.status.toUpperCase(), t[a.status] ?? t.muted)));
}

function renderResourceDetail(ctx, t, m, detail) {
  const { kind, record: r } = detail;
  let body = v_flex().w_full().gap(m.gap);
  const line = (text, color = t.foreground) => {
    body = body.child(div().text_size(textSize(m.text)).text_color(color).child(text));
  };
  const link = (id, label, target, record) => {
    body = body.child(pillButton(t, id, label, (_e, cx) => ctx.openDetail(target, record, cx)));
  };
  const taskLink = (ref, index = 0) => {
    const task = resourceTask(ctx, r.project_id, ref);
    if (task) {
      line(`${affiliation(ctx, task)} · ${stateLabel(taskState(task))} · ${task.data.title}`);
      link(`resource-task-${index}`, "Open task", "task", task);
    } else line("Linked task not visible in this snapshot.", t.muted);
  };
  line(kind === "inventoryGlobal" ? "Global" : affiliation(ctx, r), t.accent);
  if (kind === "inventoryGlobal") {
    line(`${r.inventoried_project_count} of ${r.project_count} projects inventoried · ${r.unique_asset_count} unique assets`);
    line(`${r.total_issues} issues · ${inventoryIssues(r.health_summary) || "No issues reported"}`, r.total_issues ? t.blocked : t.muted);
    for (const [id, assets] of Object.entries(r.by_machine)) line(`${resourceDevice(ctx, id)} · ${assets.length} assets`);
    for (const [provider, assets] of Object.entries(r.by_provider)) line(`${formatHumanValue(provider)} · ${assets.length} assets`);
    line("Choose a project in Inventory to check its assets, locations and sync rules.", t.muted);
  } else if (kind === "inventory") {
    line(`Coverage: ${r.coverage.status === "not_inventoried" ? "Not inventoried" : r.coverage.status} · ${r.coverage.excluded_assets_count} assets excluded`);
    line(`${r.workspaces.length} workspaces · ${r.locations.length} locations · ${r.assets.length} assets · ${r.sync_rules.length} sync rules`);
    if (r.health.total_issues) line(inventoryIssues(r.health.categories), t.blocked);
    if (r.coverage.status === "not_inventoried") line("Register a location or record an asset. Workspace bindings do not scan files.", t.muted);
    for (const [device, assets] of Object.entries(r.single_machine_loss_risk)) {
      line(`${resourceDevice(ctx, device)} · ${assets.length} assets on one machine without independent backup`, t.blocked);
    }
    line(`Recorded ${formatTimestamp(r.generated_at)} · Refresh reads records without scanning files.`, t.muted);
  } else if (kind === "agent") {
    line(`${agentName(r)} · ${r.address}`);
    line(`${r.space_name} / ${r.tab_name} · ${r.status}${r.since ? ` since ${formatTimestamp(r.since)}` : ""}`);
    line(r.status === "blocked" ? "Check the terminal for the request before continuing." :
      r.status === "done" ? "Review the terminal output. A finished session does not certify an assignment." :
      "Focus the terminal to check its current activity.", t.muted);
    body = body.child(pillButton(t, "resource-focus-agent", "Focus terminal", (_e, cx) => ctx.focusAgent(r, cx), { primary: true }));
  } else if (kind === "worker") {
    const d = r.data;
    line(`${d.harness} · ${d.model} · ${d.state}`);
    if (d.scope) line(`Scope: ${d.scope}`);
    if (d.summary) line(`Handback: ${d.summary}`);
    if (d.verification) line(`Verification: ${d.verification}`);
    if (d.disposition) line(`Disposition: ${d.disposition}`);
    line(`Device: ${resourceDevice(ctx, d.device)} · Herdr: ${d.pin.machine} / ${d.pin.terminal}`);
    line(`Turn ${d.last_turn} · Observed ${formatTimestamp(d.observed)}`);
    if (d.tokens != null) line(`${d.tokens} tokens reported`);
    if (d.artifacts?.length) line(`${d.artifacts.length} artifacts reported`);
    const next = {
      blocked: "Review the blocker with the supervising leader.",
      intervention: "Coordinate with the person controlling this terminal before resuming.",
      delivered: "Review the handback and verify its results before accepting.",
      reserved: "Check for the first worker update.",
      running: "Follow progress on the assigned task.",
    };
    if (next[d.state]) line(next[d.state], t.muted);
    taskLink(d.task_id);
  } else if (kind === "location") {
    line(`${formatHumanValue(r.location_type)} · ${resourceDevice(ctx, r.machine_id)}`);
    line(inventoryPath(r.path_or_uri));
    line(`${r.availability || "Not checked"} · Last verified: ${formatTimestamp(r.last_verified)}`);
    if (r.overlaps?.length) line(`${r.overlaps.length} overlapping locations. Check for duplicate coverage.`, t.blocked);
    if (r.availability === "inaccessible") line("Restore access on the recorded machine before repeating discovery. Existing records are retained.", t.blocked);
    else line("Registration alone does not authorize file changes.", t.muted);
  } else {
    const inv = r.project_id === ctx.selectedProjectId ? currentProjectView(ctx, "inventory").inventory : null;
    if (kind === "syncRule") {
      line(`Sync: ${formatHumanValue(r.direction)} · Updated ${formatTimestamp(r.updated_at)}`);
      line(`Source: ${resourceDevice(ctx, r.source_device_id)} · ${r.source_path}`);
      line(`Destination: ${resourceDevice(ctx, r.target_device_id)} · ${r.dest_path}`);
      line(`Writer: ${r.writer_id} · Deletes: ${formatHumanValue(r.delete_policy)}`);
      line("A configured rule does not confirm a transfer. Check for conflicts before syncing.", t.muted);
      const asset = inv?.assets.find(a => a.asset_id === r.asset_id);
      if (asset) link("resource-rule-asset", `Inspect ${asset.name}`, "asset", asset);
    } else {
      line(`${r.name} · ${formatHumanValue(r.asset_type)} · ${formatHumanValue(r.classification || "unclassified")}`);
      body = body.child(h_flex().gap(6).flex_wrap()
        .when(!ctx.fixedProject, el => el.child(pillButton(t, "asset-nexus", "Discuss in Nexus",
          (_e, cx) => ctx.discussItem(detail, cx))))
        .when(ctx._visible(r.project_id), el => el.child(pillButton(t, "asset-project", `Discuss in project: ${projectName(ctx, r.project_id)}`,
          (_e, cx) => ctx.discussItem(detail, cx, "project")))));
      line(`${r.availability} · ${formatHumanValue(r.indexing_status)} · Last verified: ${formatTimestamp(r.last_verified)}`);
      line(`Protection: ${formatHumanValue(r.protection_status)} · Independent backup: ${formatHumanValue(r.independently_backed_up)}`);
      if (inv) {
        const issues = [];
        for (const [key, rows] of Object.entries(inv.health.categories)) {
          if (rows.some(row => row.asset_id === r.asset_id || row.asset_ids?.includes(r.asset_id))) issues.push(formatHumanValue(key));
        }
        if (issues.length) line(`Health: ${issues.join(" · ")}`, t.blocked);
      }
      if (r.policy?.excluded) line("Excluded from inventory health checks.", t.muted);
      else if (!r.independently_backed_up) line("Check independent backup coverage. A synchronized copy is not a backup.", t.blocked);
      if (!r.locations?.length) line("No storage locations recorded. Check the asset reference.", t.blocked);
      r.locations?.forEach((copy, i) => {
        const location = inv?.locations.find(l => l.location_id === copy.location_id);
        const path = inventoryPath(copy.path || copy.path_or_uri || location?.path_or_uri) || copy.location_id;
        const role = r.authoritative_location_id && copy.location_id === r.authoritative_location_id ? "Authoritative" : "Copy";
        line(`${role} · ${resourceDevice(ctx, copy.machine_id || location?.machine_id)} · ${path || "Path not recorded"}`);
        if (location) link(`resource-location-${i}`, "Inspect location", "location", location);
      });
      r.task_refs?.forEach(taskLink);
    }
  }
  return body;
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
  const conflicts = ctx.peerConflicts;
  const invHealth = ctx.inventoryHealth || null;

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Machines & Transport",
      `${machines.length} enrolled · ${peers.length} peer(s) · ${conflicts ? `${conflicts.length} conflict(s)` : "Conflicts unavailable"}`,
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
    .when(Boolean(conflicts?.length), el => el.child(
      v_flex().gap(5).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.blocked)
        .child(div().text_size(textSize(m.text)).font_semibold().text_color(t.blocked).child("Concurrent changes need review"))
        .child(div().text_size(textSize(11.5)).text_color(t.muted).child(
          "Neither machine wins automatically. Inspect all current versions with peer.conflicts before resolving."))
        .child(communicationRows(ctx, t, conflicts, "peerConflictPage", "conflicts", item =>
          div().text_size(textSize(m.text)).text_color(t.foreground).child(
            `${projectName(ctx, item.project_id)} · ${formatHumanValue(item.kind)} · ${item.heads.length} versions`)))))
    .when(Boolean(integrity), el => {
      const iState = String(integrity.state || "pending");
      const iTone = iState === "failed" ? "failed" : iState === "verified" ? "verified" : iState === "checking" ? "connecting" : "partial";
      return el.child(inspectable(v_flex().id("integrity"), ctx, "integrity", integrity)
        .gap(5).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(iState === "failed" ? (t.ansi1 ?? t.blocked) : t.border)
        .child(h_flex().justify_between().items_center()
          .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child("LOCAL REVISION INTEGRITY"))
          .child(statusBadge(t, iTone, `INTEGRITY: ${iState.toUpperCase()}`)))
        .child(div().text_size(textSize(11.5)).text_color(t.foreground).child(
          `Checked: ${integrity.checked ?? 0}${integrity.through_sequence !== undefined ? ` / seq ${integrity.through_sequence}` : ""} · Last verified: ${formatTimestamp(integrity.last_verified)}${integrity.next_check ? ` · Next check: ${formatTimestamp(integrity.next_check)}` : ""}`
        ))
        .when(Boolean(integrity.error), elE => elE.child(
          div().text_size(textSize(11.5)).text_color(t.ansi1 ?? t.blocked).child(String(integrity.error))
        )));
    })
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child("ENROLLED MACHINES"))
      .when(machines.length === 0, el => el.child(
        div().text_size(textSize(11.5)).text_color(t.dim).child("No machine list loaded yet. Click Refresh to query machine.list & peer.status.")
      ))
      .children(machines.map(dev => {
        const did = String(dev.device_id ?? "");
        const active = (selectedId || mh?.device_id) === did;
        const label = `${resourceDevice(ctx, did)} · Global`;
        const st = dev.revoked ? "revoked" : dev.local ? "local" : "verified";
        return h_flex().id(`mach-row-${did}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6)
          .bg(active ? t.selected : t.raised).border_1().border_color(active ? t.accent : t.border)
          .cursor_pointer().on_click((_e, cx) => ctx.openDetail("machine", dev, cx))
          .child(statusBadge(t, st, dev.local ? "LOCAL" : dev.revoked ? "REVOKED" : "PEER"))
          .child(div().flex_1().min_w(0).truncate().text_size(textSize(m.text)).text_color(t.foreground).child(label))
          .child(pillButton(t, `mach-inspect-${did}`, active ? "Selected" : "Inspect", (_e, cx) => {
            cx.stop_propagation();
            ctx.inspectMachine(did, cx);
          }, { primary: active, disabled: readOnly }));
      })))
    .when(Boolean(mh), el => el.child(machineHealth(ctx, t, m, mh, diag)))
    .child(peerTransport(ctx, t, m, peerSt, peers, invHealth));
}

function machineHealth(ctx, t, m, mh, diag) {
  const localStatus = mh.device_id === ctx.machineLocalStatus?.device_id ? ctx.machineLocalStatus : null;
  const sample = mh.sample || {};
  const protection = mh.protection;
  const findings = Object.entries(mh.findings || {});
  const components = Object.entries(sample.components || {});
  return v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(mh.state === "online" ? t.border : t.blocked)
        .child(h_flex().justify_between().items_center()
          .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child(`MACHINE HEALTH · ${mh.machine_name || mh.alias || resourceDevice(ctx, mh.device_id)}`))
          .child(h_flex().gap(6)
            .child(statusBadge(t, mh.state || "unknown"))
            .child(statusBadge(t, mh.link || "unknown", `LINK: ${String(mh.link || "unknown").toUpperCase()}`))))
        .child(div().text_size(textSize(11.5)).text_color(t.foreground).child(
          `OS: ${sample.os || localStatus?.os || "unknown"} ${sample.arch || localStatus?.arch || ""} · CPU: ${sample.cpu_count ?? localStatus?.cpu_count ?? "?"} · Free disk: ${formatBytes(sample.free_bytes ?? localStatus?.free_bytes)} · DB: ${formatBytes(sample.database_bytes ?? localStatus?.database_bytes)}`
        ))
        .child(div().text_size(textSize(11)).text_color(t.dim).child(
          `Last verified: ${formatTimestamp(mh.last_verified)} · Active workloads: ${sample.active ?? 0} · Known conflicts: ${mh.conflicts_known_locally ?? 0}${mh.copies_unverified ? " · Remote copies unverified" : ""}`
        ))
        .when(findings.length > 0, el2 => el2.child(
          h_flex().gap(5).flex_wrap().children(findings.map(([k, count]) =>
            div().px(6).py(2).rounded(4).bg(t.raised).border_1().border_color(t.blocked).text_size(textSize(11)).text_color(t.blocked).child(`${k.replace(/_/g, " ")}${count > 1 ? ` (${count})` : ""}`)
          ))
        ))
        .when(components.length > 0, el2 => el2.child(
          h_flex().gap(6).flex_wrap().items_center()
            .child(div().text_size(textSize(11)).text_color(t.dim).child("Components:"))
            .children(components.map(([name, info]) =>
              div().px(7).py(2).rounded(5).bg(t.raised).border_1().border_color(t.border).text_size(textSize(11)).text_color(info?.discoverable ? t.done : t.dim)
                .child(`${name}: ${info?.installed || (info?.discoverable ? "found" : "missing")}`)
            ))
        ))
        .when(Boolean(protection), el2 => el2.child(
          div().text_size(textSize(11)).text_color(t.muted).child(
            `Protection (${protection.coverage ?? "known"}): ${protection.known_unique_originals ?? 0} unique original(s) · ${protection.originals_unconfirmed ?? 0} unconfirmed · backup verified: ${formatTimestamp(protection.independent_backup_verified)} · tested restore: ${formatTimestamp(protection.tested_restore)}`
          )
        ))
        .when(Boolean(diag), el2 => el2.child(
          v_flex().p(8).gap(4).rounded(6).bg(t.raised).border_1().border_color(t.accent)
            .child(div().text_size(textSize(11)).font_semibold().text_color(t.accent).child("DIAGNOSTICS (READ-ONLY)"))
            .child(div().text_size(textSize(11)).text_color(t.foreground).child(`Recommended checks: ${formatHumanValue(diag.checks)}`))
            .when(Array.isArray(diag.possible_causes) && diag.possible_causes.length > 0, el3 => el3.child(
              div().text_size(textSize(11)).text_color(t.blocked).child(`Possible causes: ${formatHumanValue(diag.possible_causes)}`)
            ))
            .child(div().text_size(textSize(11)).text_color(t.dim).child(String(diag.remedy || "")))
        ));
}

function peerTransport(ctx, t, m, peerSt, peers, invHealth) {
  return v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(h_flex().justify_between().items_center()
        .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.muted).child("PEER TRANSPORT & REPLICATION"))
        .when(Boolean(peerSt), el => el.child(
          div().text_size(textSize(11)).text_color(t.dim).child(
            `seq ${peerSt.sequence ?? 0} · policy epoch ${peerSt.projection_epoch ?? 0} · cleanup pending: ${peerSt.cleanup_pending ? "yes" : "no"}`
          )
        )))
      .when(peers.length === 0, el => el.child(
        div().text_size(textSize(11.5)).text_color(t.dim).child("No remote peers enrolled. Use the local owner CLI to manage peers.")
      ))
      .children(peers.map((p, i) => {
        const r = p.route && typeof p.route === "object" ? p.route : {};
        const transport = r.transport || (r.host ? "tcp" : "none");
        const role = r.receiver === true ? "receiver" : r.receiver === false ? "sender" : r.server === true ? "server" : r.server === false ? "client" : "n/a";
        const targetText = r.route || (r.host ? `${r.host}:${r.port}` : "unconfigured");
        const hasProgress = typeof r.sent === "number" || typeof r.remaining === "number";
        const prog = formatProgressBar(r.sent, r.remaining, r.complete === true);
        const failures = typeof r.failures === "number" ? r.failures : 0;
        const issue = hasRouteIssue(p) && routeIssue(ctx, p);
        const badgeState = p.revoked
          ? "revoked"
          : issue
            ? "held"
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
          : issue
            ? issue.label
            : r.complete === true
              ? "COMPLETE"
              : r.remaining > 0
                ? `SYNCING ${prog.pct}%`
                : r.verified === true
                  ? "VERIFIED"
                  : r.enabled
                    ? "UNCONFIRMED"
                    : "DISABLED";

        return inspectable(v_flex().id(`peer-row-${p.device_id ?? i}`), ctx, "peer", p).px(8).py(7).gap(4).rounded(6).bg(t.raised)
          .border_1().border_color((p.revoked || issue) ? t.blocked : r.complete ? t.done : t.border)
          .child(h_flex().justify_between().items_center()
            .child(div().text_size(textSize(11.5)).font_medium().text_color(t.foreground).child(`${resourceDevice(ctx, p.device_id)} · Global`))
            .child(h_flex().gap(5)
              .child(div().px(6).py(1).rounded(4).bg(t.surface).text_size(textSize(10.5)).text_color(t.accent).child(`${transport} · ${role}`))
              .child(statusBadge(t, badgeState, badgeLabel))))
          .child(div().text_size(textSize(11)).text_color(t.dim).truncate().child(
            `Target: ${targetText}${r.wake ? ` · wake: ${r.wake}` : ""} · verified: ${r.verified === true ? "yes" : "no"} · last verified: ${formatTimestamp(r.last_verified)} · failures: ${failures}`
          ))
          .when(hasProgress, elP => elP.child(
            div().text_size(textSize(11)).text_color(r.complete ? t.done : t.accent).child(
              `Progress [${prog.bar}] ${prog.pct}% · sent ${prog.sent} · remaining ${prog.remaining} · complete: ${r.complete ? "yes" : "no"}`
            )
          ))
          .when(Boolean(issue), elE => elE.child(
            div().text_size(textSize(11)).text_color(t.blocked).child(issue.remedy)
          ))
          .when(Boolean(p.next_action), elN => elN.child(
            div().text_size(textSize(11)).text_color(t.blocked).truncate().child(String(p.next_action))
          ));
      }))
    .when(Boolean(invHealth), el => el.child(
      h_flex().px(10).py(6).justify_between().items_center().rounded(7).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(textSize(11.5)).text_color(t.muted).child(invHealth.has_inventory
          ? `Inventory health across devices: ${invHealth.total_issues} issue(s)` : "Not inventoried"))
        .child(pillButton(t, "mach-jump-inv", "Open Inventory", (_e, cx) => ctx.setActivity("inventory", cx, true)))
    ));
}

// ---------------------------------------------------------------------------
// 8. Activity & Undo (NEW)
// ---------------------------------------------------------------------------

export function renderActivityView(ctx, t, m) {
  const readOnly = !ctx.client.isConnected();
  const changes = projectRows(ctx, ctx.recentChanges);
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
      h_flex().gap(6).items_center().flex_wrap().p(8).rounded(7).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(textSize(11)).text_color(t.dim).child("Operation lookup:"))
        .child(Input.new(ctx.outcomeLookupInput).h(textSize(26)).min_w(120).flex_1().px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(textSize(11.5)).text_color(t.foreground))
        .child(pillButton(t, "act-lookup-btn", "Check request_id", (_e, cx) => ctx.lookupOperationId(cx), { disabled: readOnly }))
        .when(Boolean(ctx.outcomeLookupResult), el2 => el2.child(
          div().text_size(textSize(11)).text_color(t.accent).child(formatHumanValue(ctx.outcomeLookupResult))
        ))
    ))
    .when(Boolean(undoPrev), el => el.child(
      v_flex().p(m.pad).gap(6).rounded(8).bg(t.surface).border_1().border_color(t.blocked)
        .child(h_flex().justify_between().items_center()
          .child(statusBadge(t, "held", "UNDO PREVIEW ONLY"))
          .child(pillButton(t, "undo-clear", "Dismiss", (_e, cx) => ctx.back(cx))))
        .child(div().text_size(textSize(11.5)).text_color(t.foreground).child(
          `${projectName(ctx, undoPrev.project_id)} · ${undoPrev.kind} · restore fields: ${formatHumanValue(undoPrev.restore)} · held fields: ${formatHumanValue(undoPrev.held)}`
        ))
        .child(div().text_size(textSize(11)).text_color(t.dim).child(
          `before ${String(undoPrev.before || "").slice(0, 12)} → after ${String(undoPrev.after || "").slice(0, 12)} · expected ${String(undoPrev.expected || "").slice(0, 12)}${undoPrev.preview ? ` · token ${String(undoPrev.preview).slice(0, 16)}` : " · local diff preview"}`
        ))
        .child(div().text_size(textSize(11)).text_color(t.blocked).child(
          "To apply this undo, pass the current preview to maven --root <data-directory> call activity.undo."
        ))
    ))
    .when(Boolean(histTarget), el => el.child(
      v_flex().p(m.pad).gap(6).rounded(8).bg(t.surface).border_1().border_color(t.accent)
        .child(div().w_full().text_size(textSize(11.5)).font_semibold().text_color(t.accent)
          .child(`REVISION HISTORY · ${projectName(ctx, histTarget.project_id)} · ${revisions.at(-1)?.data?.title || histTarget.kind} (${revisions.length})`))
        .when(!revisions.length, el => el.child(div().text_size(textSize(11.5)).text_color(t.muted)
          .child(histTarget.loading ? "Loading history…" : histTarget.error || "No retained revisions for this record.")))
        .children(revisions.map((rev, idx) => {
          const prevRev = idx > 0 ? revisions[idx - 1] : null;
          const canPreviewUndo = Boolean(prevRev) && ["task", "project", "knowledge"].includes(histTarget.kind);
          const summary = rev.data?.title || rev.data?.state || formatHumanValue(Object.keys(rev.data || {}));
          return inspectable(v_flex().id(`rev-row-${idx}`), ctx, "revision", rev, {
            target: histTarget, before: canPreviewUndo ? prevRev : null,
          }).px(8).py(6).gap(4).rounded(5).bg(t.raised)
            .child(h_flex().gap(8).items_center().flex_wrap()
              .child(div().text_size(textSize(11)).font_semibold().text_color(t.accent)
                .child(`v${idx + 1} · ${String(rev.revision || "").slice(0, 10)}`))
              .child(div().max_w_full().text_size(textSize(11)).text_color(t.muted).child(revisionDate(rev)))
              .when(canPreviewUndo, el => el.child(pillButton(t, `rev-undo-${idx}`, "Preview Undo",
                (_e, cx) => ctx.previewUndo(histTarget, prevRev, rev, cx), { disabled: readOnly }))))
            .child(div().text_size(textSize(11.5)).text_color(t.foreground)
              .child(`${summary}${rev.data?.state ? ` [${histTarget.kind === "task" ? stateLabel(rev.data.state) : formatHumanValue(rev.data.state)}]` : ""}`));
        }))
    ))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.muted).child("RECENT STORE ACTIVITY"))
      .when(changes.length === 0, el => el.child(
        div().text_size(textSize(11.5)).text_color(t.dim).child("No recent changes loaded. Click Refresh to read the local change log.")
      ))
      .children(actPg.items.map((ch, i) => {
        const kind = String(ch.kind ?? "record");
        const undoable = ["task", "project", "knowledge"].includes(kind);
        return inspectable(h_flex().id(`chg-row-${actPg.start + i}`), ctx, "change", ch)
          .min_h(28).px(8).py(4).gap(8).items_center().flex_wrap().rounded(5).bg(t.raised)
          .child(div().text_size(textSize(11)).font_semibold().text_color(t.accent).child(kind.replace(/[._]/g, " ").replace(/^./, c => c.toUpperCase())))
          .child(div().max_w_full().text_size(textSize(11)).text_color(t.muted).child(revisionDate(ch)))
          .when(!kind.startsWith("vault_"), el => el.child(div().flex_1().min_w(0).truncate().text_size(textSize(11.5))
            .text_color(t.foreground).child(kind === "project" ? projectName(ctx, ch.project_id) : String(ch.id ?? ""))))
          .when(kind !== "project", el => el.child(div().text_size(textSize(11)).text_color(t.dim).truncate().child(affiliation(ctx, ch))))
          .when(undoable, el2 => el2.child(
            pillButton(t, `chg-hist-${actPg.start + i}`, "History", (_e, cx) => ctx.inspectRecordHistory(ch.project_id, kind, ch.id, cx), { disabled: readOnly })
          ));
      }))
      .when(Boolean(actPager), elP => elP.child(actPager)))
    .when(effects.length > 0 || jobs.length > 0 || jobExcs.length > 0, el => el.child(
      v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.muted).child(`EFFECTS (${effects.length}) & JOBS (${jobs.length}) · ${jobExcs.length} EXCEPTION(S)`))
        .children([["effect", effects], ["job", jobs], ["exception", jobExcs]].map(([kind, records]) =>
          communicationRows(ctx, t, records, `activity-${kind}`, kind, (record, i) => {
            const data = record.data || record;
            return inspectable(h_flex().id(`activity-${kind}-${i}`), ctx, kind, record)
              .min_h(28).gap(6).px(8).items_center().rounded(5).bg(t.raised)
              .child(div().text_size(textSize(11)).text_color(kind === "exception" ? t.blocked : t.accent)
                .child(`${kind.toUpperCase()} · ${data.status || data.state || "Unknown"}`))
              .child(div().flex_1().min_w(0).truncate().text_size(textSize(11.5)).text_color(t.foreground)
                .child(String(data.title || data.name || data.reason || data.action_type || data.workflow_id || record.id || kind)))
              .child(div().text_size(textSize(11)).text_color(t.muted).child(affiliation(ctx, record, "Global")));
          })))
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
        .child(pillButton(t, "hlth-machines", "Machines", (_e, cx) => ctx.setActivity("machines", cx, true)))
        .child(pillButton(t, "hlth-activity", "Activity", (_e, cx) => ctx.setActivity("activity", cx, true)))
        .child(pillButton(t, "hlth-settings", "Settings", (_e, cx) => ctx.setActivity("settings", cx, true)))
    ))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child("SESSION BOUNDARY"))
      .child(div().text_size(textSize(m.text)).text_color(t.foreground).child(
        `Status: ${ctx.client.status} · sequence=${ctx.client.sequence}${health.version ? ` · version=${health.version}` : ""}${ctx.client.lastLatencyMs !== null ? ` · latency ${ctx.client.lastLatencyMs}ms` : ""}`
      ))
      .child(div().text_size(textSize(m.text)).text_color(liveBuild && health.dirty ? t.blocked : t.foreground).child(
        liveBuild ? `Running build: ${health.build_id ?? "unknown"} · ${health.mode}${health.dirty ? " · DIRTY" : ""}`
          : "Running build: unverified"
      ))
      .child(div().text_size(textSize(11.5)).text_color(t.dim).child(`Runtime root: ${ctx.client.runtimeRoot}`))
      .child(div().text_size(textSize(11.5)).text_color(t.dim).child(
        `Instance: ${ctx.client.instanceId ?? "unverified"} · coverage: ${coverage} · snapshots: ${ctx.snapshotCount ?? 0} (${formatBytes(ctx.lastSnapshotBytes ?? 0)}) · tickets: ${ctx.client.ticketFetchCount ?? 0} · owner_proof=false`
      ))
      .when(Boolean(tProg), el => el.child(
        div().text_size(textSize(11.5)).text_color(tProg.integrityState === "failed" || tProg.failedRoutes > 0 ? t.blocked : t.muted).child(
          `Integrity: ${tProg.integrityState || "unknown"} (${tProg.integrityChecked} checked) · Peer routes: ${tProg.activeRoutes} active (${tProg.completeRoutes} complete, ${tProg.failedRoutes} failed)${tProg.total > 0 ? ` · Transfer [${tProg.bar}] ${tProg.pct}% (${tProg.remaining} remaining)` : ""}`
        )
      ))
      .when(conflicts > 0, el => el.child(statusBadge(t, "held", `${conflicts} CONFLICT(S) PENDING REVIEW`)))
      .when(Boolean(ctx.client.lastError), el => el.child(
        div().text_size(textSize(11.5)).text_color(t.ansi1 ?? t.blocked).child(`Last error: ${ctx.client.lastError}`)
      )))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.muted).child("ENABLED CAPABILITIES"))
      .when(extensions.length === 0, el => el.child(
        div().text_size(textSize(11.5)).text_color(t.dim).child("Core public runtime only (no private extensions enabled).")
      ))
      .when(extensions.length > 0, el => el.child(
        h_flex().gap(6).flex_wrap().children(extensions.map(ext =>
          inspectable(div().id(`cap-${ext}`), ctx, "capability", { name: ext })
            .px(7).py(2).rounded(5).bg(t.raised).border_1().border_color(t.border).text_size(textSize(11)).text_color(t.accent).child(`${ext} · Global`)
        ))
      )))
    .when(heldNotices.length > 0, el => el.child(
      v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.blocked)
        .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.blocked).child("HELD / ATTENTION NOTICES"))
        .children(heldNotices.map(n =>
          inspectable(h_flex().id(`held-${n.area}`), ctx, "notice", n).gap(8).items_center().px(6).py(4).rounded(5).bg(t.raised)
            .child(statusBadge(t, "held", `${n.area} · Global`))
            .child(div().flex_1().min_w(0).text_size(textSize(11.5)).text_color(t.foreground).child(n.message))
        ))
    ))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.muted).child("BACKGROUND SERVICES"))
      .when(services.length === 0, el => el.child(div().text_size(textSize(11.5)).text_color(t.dim).child("No background services reported.")))
      .children(services.map(([name, state]) =>
        inspectable(h_flex().id(`service-${name}`), ctx, "service", { name, state })
          .min_h(26).justify_between().items_center().px(8).rounded(5).bg(t.raised)
          .child(div().text_size(textSize(11.5)).text_color(t.foreground).child(`${name} · Global`))
          .child(statusBadge(t, state === "started" ? "started" : state === "stopped" ? "stopped" : "held", formatHumanValue(state).toUpperCase()))
      )));
}

// ---------------------------------------------------------------------------
// 10. Settings (NEW)
// ---------------------------------------------------------------------------

function accessCard(ctx, t, m) {
  const access = ctx.access;
  const card = v_flex().gap(8).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
    .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child("1Password access"))
    .child(div().text_size(textSize(11.5)).text_color(t.foreground).child(
      "One service account is used on this machine. 1Password controls access to each vault. Explicit references never fall back to the default."));
  if (!access || !ctx.client.isConnected() || access.session !== ctx.client.sessionId) {
    return card.child(div().text_size(textSize(11)).text_color(t.dim).child("Current access unavailable. Connect and refresh Settings."));
  }
  if (!access.policy) return card.child(div().text_size(textSize(11.5)).text_color(t.blocked).child(access.notice));
  const { mode, vault_id } = access.policy;
  const enabled = mode === "service";
  const current = enabled ? "Service account" : mode === "disabled" ? "Disabled" : "Not configured";
  card.child(div().text_size(textSize(11.5)).text_color(t.foreground).child(`Current access: ${current}`));
  if (!vault_id) {
    return card
      .child(div().text_size(textSize(11.5)).text_color(t.muted).child("No service account provisioned. Run locally with the default vault ID:"))
      .child(div().text_size(textSize(11.5)).text_color(t.accent).child("maven-secrets access provision --vault-id ID"))
      .child(div().text_size(textSize(11)).text_color(t.muted).child("Enter the service account token only at the hidden prompt, then refresh Settings."));
  }
  return card
    .child(div().text_size(textSize(11.5)).text_color(t.foreground).child(`Default vault ID: ${vault_id}`))
    .child(div().text_size(textSize(11)).text_color(t.muted).child(
      "Disabling blocks new 1Password reads, setup and rotation. Cached sessions and work in progress continue. OAuth grants are not revoked."))
    .child(h_flex().gap(6).items_center()
      .child(pillButton(t, "set-access", access.saving ? "Saving…" : enabled ? "Disable access" : "Resume access",
        (_e, cx) => ctx.toggleAccess(access, cx), { primary: !enabled, disabled: access.saving || ctx.client.scope !== "ui.read_write" }))
      .when(Boolean(access.notice), el => el.child(div().text_size(textSize(11)).text_color(t.foreground).child(access.notice))));
}

export function renderSettingsView(ctx, t, m, layoutOpts = {}) {
  const readOnly = !ctx.client.isConnected();
  const info = ctx.settingsData || {};
  const skills = Array.isArray(info.skills) ? info.skills : [];
  const rules = Array.isArray(info.rules) ? info.rules : [];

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
      .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child("RUNTIME CONNECTION"))
      .child(div().text_size(textSize(11.5)).text_color(t.foreground).child(
        `Helper binary: ${ctx.client.helperBin} · Status: ${ctx.client.status} · Connected: ${ctx.client.isConnected() ? "yes" : "no"} · Attempts: ${ctx.client.reconnectAttempts}${ctx.client.lastLatencyMs !== null ? ` · Ping: ${ctx.client.lastLatencyMs}ms` : ""}`
      ))
      .when(Boolean(ctx.client.lastError), el => el.child(
        div().text_size(textSize(11.5)).text_color(t.ansi1 ?? t.blocked).child(`Last error: ${ctx.client.lastError}`)
      ))
      .when(Boolean(ctx.runtimeRootInput), el => el.child(
        h_flex().gap(6).items_center().flex_wrap()
          .child(div().text_size(textSize(11)).text_color(t.dim).child("Data directory:"))
          .child(Input.new(ctx.runtimeRootInput).h(textSize(28)).min_w(120).flex_1().px(8).rounded(6).border_1().border_color(t.input).bg(t.background).text_size(textSize(11.5)).text_color(t.foreground))
          .child(pillButton(t, "set-apply-root", "Apply & Reconnect", (_e, cx) => ctx.applyRuntimeRoot(cx), {
            primary: true,
            hint: "Save the local service data directory and reconnect",
          }))
      )))
    .child(accessCard(ctx, t, m))
    .child(v_flex().gap(8).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.accent).child("WORKSPACE PREFERENCES (LOCAL UI STATE)"))
      .child(div().text_size(textSize(11.5)).text_color(t.muted).child(
        `Herdr layout options — density: ${layoutOpts.density || "comfortable"} · sidebar button: ${layoutOpts.sidebar_button || "rail"} (adjust in Herdr Settings > Look)`
      ))
      .child(h_flex().gap(6).items_center()
        .child(div().text_size(textSize(m.text)).text_color(t.foreground).child(`Nexus text size · ${scale}%`))
        .flex_wrap()
        .children(sizes.map(value => pillButton(t, `nx-text-${value}`, value === 100 ? "Reset (100%)" : `${value}%`,
          (_e, cx) => ctx.changeTextScale(value, cx), { primary: scale === value }))))
      .child(h_flex().gap(6).items_center().flex_wrap()
        .child(div().text_size(textSize(11)).text_color(t.dim).child("Tasks per page:"))
        .children([25, 50, 100].map(sz =>
          pillButton(t, `set-tpg-${sz}`, String(sz), (_e, cx) => ctx.updateUiPreference("tasksPageSize", sz, cx), {
            primary: (ctx.tasksPageSize || 50) === sz,
          })
        )))
      .child(h_flex().gap(6).items_center()
        .child(div().text_size(textSize(11)).text_color(t.dim).child("Inbox page size:"))
        .children([25, 50, 100].map(sz =>
          pillButton(t, `set-pg-${sz}`, String(sz), (_e, cx) => ctx.updateUiPreference("inboxPageSize", sz, cx), {
            primary: ctx.inboxPageSize === sz,
          })
        )))
      .child(h_flex().gap(6).items_center()
        .child(div().text_size(textSize(11)).text_color(t.dim).child("Calendar defaults:"))
        .child(pillButton(t, "set-cal-mirrors", ctx.calHideMirrors ? "Hide mirrors: On" : "Hide mirrors: Off", (_e, cx) => ctx.updateUiPreference("calHideMirrors", !ctx.calHideMirrors, cx), {
          primary: ctx.calHideMirrors,
        }))
        .child(pillButton(t, "set-cal-hidden", ctx.calIncludeHidden ? "Include hidden: On" : "Include hidden: Off", (_e, cx) => ctx.updateUiPreference("calIncludeHidden", !ctx.calIncludeHidden, cx), {
          primary: ctx.calIncludeHidden,
        })))
      .child(h_flex().gap(6).items_center()
        .child(div().text_size(textSize(11)).text_color(t.dim).child("Agent filter:"))
        .children(["all", "local", "remote"].map(f =>
          pillButton(t, `set-mf-${f}`, f[0].toUpperCase() + f.slice(1), (_e, cx) => ctx.updateUiPreference("machineFilter", f, cx), {
            primary: ctx.machineFilter === f,
          })
        ))))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(textSize(11.5)).font_semibold().text_color(t.muted).child("SECURITY, RECOVERY & CATALOG (READ-ONLY)"))
      .child(div().text_size(textSize(11.5)).text_color(t.foreground).child(
        `Skills: ${skills.length} · Rules: ${rules.length} · Vault sources: ${info.sourceCount ?? "unavailable"}`
      ))
      .when(Boolean(info.recoveryAuthority), el => el.child(
        div().text_size(textSize(11)).text_color(t.dim).truncate().child(`Recovery authority: ${formatHumanValue(info.recoveryAuthority)}`)
      ))
      .when(Boolean(info.secretStoreStatus), el => el.child(
        div().text_size(textSize(11)).text_color(t.dim).truncate().child(`OS secret store: ${formatHumanValue(info.secretStoreStatus)}`)
      ))
      .when(Boolean(info.localBindingReadiness), el => el.child(
        div().text_size(textSize(11)).text_color(t.dim).truncate().child(`Local binding readiness: ${formatHumanValue(info.localBindingReadiness)}`)
      ))
      .when(Boolean(info.mailAdapterReadiness), el => el.child(
        div().text_size(textSize(11)).text_color(t.dim).truncate().child(`Mail adapter readiness: ${formatHumanValue(info.mailAdapterReadiness)}`)
      ))
      .when(Boolean(info.templatesInfo), el => el.child(
        div().text_size(textSize(11)).text_color(t.dim).truncate().child(`Templates ready: ${formatHumanValue(info.templatesInfo.exists)}`)
      ))
      .child(div().text_size(textSize(11)).text_color(t.dim).child(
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
      .child(div().text_size(textSize(11.5)).font_semibold().text_color(hasPartial ? t.blocked : t.accent).child(
        handoff ? `DISCUSS HANDOFF · ${handoff.handoff_id}` : "DISCUSS PREVIEW (READ-ONLY · NO AUTO-SEND)"
      ))
      .child(statusBadge(t, handoff ? handoff.status : preview.resolution_status)))
    .when(Boolean(preview), el => el.child(
      div().text_size(textSize(11.5)).text_color(t.foreground).child(
        `Target: ${preview.target_kind === "project" ? `Project: ${projectName(ctx, preview.project_id)}` : "verified Nexus leader"} · ${rowsText} · loaded ${preview.loaded_count} · missing ${(preview.missing_ids || []).length} · ambiguous ${(preview.ambiguous_ids || []).length}`
      )
    ))
    .when(hasPartial && !handoff, el => el.child(
      div().text_size(textSize(11)).text_color(t.blocked).child(
        "Partial or ambiguous selection cannot be staged. Resolve missing/ambiguous items and re-preview."
      )
    ))
    .when(Boolean(handoff?.receipt), el => el.child(
      div().text_size(textSize(11.5)).text_color(t.done).child(
        `Harness receipt (${handoff.receipt.source}): loaded ${handoff.receipt.count} · missing ${handoff.receipt.missing_ids.length}`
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
