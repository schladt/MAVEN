// Refined dark charcoal & restrained cyan/teal views for MAVEN // NEXUS.
// Supports daily work against real runtime.UI contracts:
// - Frozen Inbox (inbox.open, stable row numbers, bulk inbox.decide, inbox.preview with owner-control notice)
// - Calendar overlays, hidden-calendar toggle & hide_mirrors (calendar.list, calendar.source.list)
// - Tasks with due dates (data.due), blockers (blocked_by + blocker_note), reopen, and focus pinning (focus.save)
// Zero raw JSON output and zero [object Object].

import { div } from "gpui-kit";
import { h_flex, v_flex, Input } from "gpui-base";

export const ACTIVITIES = [
  { id: "today", label: "Today", glyph: "◈", projections: ["projects", "tasks", "plan", "calendar", "health"] },
  { id: "inbox", label: "Inbox", glyph: "✉", projections: ["inbox", "projects", "health"] },
  { id: "calendar", label: "Calendar", glyph: "▦", projections: ["calendar", "health"] },
  { id: "projects", label: "Projects & Tasks", glyph: "▤", projections: ["projects", "tasks", "health"] },
  { id: "knowledge", label: "Knowledge & Files", glyph: "◇", projections: ["projects", "tasks", "health"] },
  { id: "workforce", label: "Workforce", glyph: "◎", projections: ["workers", "projects", "health"] },
  { id: "health", label: "System & Health", glyph: "✚", projections: ["health", "workers", "projects"] },
];

export const TASK_STATES = [
  { value: "open", label: "Not started" },
  { value: "in_progress", label: "In progress" },
  { value: "blocked", label: "Blocked" },
  { value: "completed", label: "Completed" },
  { value: "cancelled", label: "Dropped" },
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
  return [];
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

function formatHumanValue(val) {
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
    connecting: { color: t.working, sym: "◐", text: label || "CONNECTING" },
    disconnected: { color: t.blocked, sym: "○", text: label || "OFFLINE · READ-ONLY" },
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

export function renderTodayView(ctx, t, m) {
  const snap = ctx.snapshot || {};
  const tasks = normalizeItems(snap.tasks);
  const calendar = ctx.calendarRows ?? normalizeItems(snap.calendar);
  const plan = normalizeItems(snap.plan);
  const projects = normalizeItems(snap.projects);
  const focusItems = (Array.isArray(ctx.focusItems) ? ctx.focusItems : []).filter(f => f?.data?.active !== false);
  const readOnly = !ctx.client.isConnected();
  const planNotice = typeof snap.health?.plan === "string" ? snap.health.plan : null;
  const activeTasks = tasks.filter(r => {
    const st = taskState(r);
    return st !== "completed" && st !== "cancelled";
  });

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(t, m, "Today", `${activeTasks.length} active tasks · ${focusItems.length} focused · ${calendar.length} events · ${projects.length} projects`))
    .when(Boolean(planNotice), el => el.child(capabilityBanner(t, m, "PLAN HELD", planNotice)))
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
        .child(div().text_size(11.5).font_semibold().text_color(t.accent).child("PLAN & FOCUS BLOCKS"))
        .children(plan.slice(0, 8).map((b, i) => {
          const tag = b.pinned || b.row_type === "focus_block"
            ? "■ FOCUS"
            : b.row_type === "commitment"
              ? "● SCHED"
              : b.category === "waiting"
                ? "▲ WAIT"
                : b.authorization_required
                  ? "◆ DELEG"
                  : "▸ PLAN";
          return h_flex().id(`plan-${i}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
            .child(div().text_size(11).text_color(b.category === "waiting" ? t.blocked : t.accent).child(tag))
            .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(String(b.title ?? b.label ?? "Block")))
            .child(div().text_size(11).text_color(t.dim).truncate().child(formatPlanReason(b)));
        }))
    ))
    .child(
      v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("PRIORITY TASKS (SELECT WITHOUT MUTATING)"))
        .when(activeTasks.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No active tasks in current snapshot.")))
        .children(activeTasks.slice(0, 12).map((rec, idx) => renderTaskRow(ctx, t, m, rec, idx + 1)))
    )
    .child(
      v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
        .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("COMMITMENTS"))
        .when(calendar.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No calendar entries reported.")))
        .children(calendar.slice(0, 6).map((ev, i) =>
          h_flex().id(`today-cal-${i}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
            .child(div().text_size(11).text_color(ev.mirror ? t.dim : ev.conflict ? t.blocked : t.accent)
              .child(ev.mirror ? "◇ MIRROR" : ev.conflict ? "▲ CONFLICT" : `● ${String(ev.availability ?? "busy").toUpperCase()}`))
            .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(String(ev.title ?? ev.summary ?? "Private Busy")))
            .child(div().text_size(11).text_color(t.dim).child(String(ev.local_start ?? ev.start ?? "")))
        ))
    );
}

export function renderInboxView(ctx, t, m) {
  const snap = ctx.snapshot || {};
  const review = ctx.inboxReview;
  const items = review ? normalizeItems(review) : normalizeItems(snap.inbox);
  const projects = normalizeItems(snap.projects);
  const selectedNums = ctx.selectedInboxNumbers || new Set();
  const selectedRecIds = ctx.selectedInboxRecordIds || new Set();
  const readOnly = !ctx.client.isConnected();
  const inboxNotice = typeof snap.health?.inbox === "string" ? snap.health.inbox : null;
  const inboxEnabled = hasCapability(snap, "inbox");
  const heldCount = items.filter(it => Boolean(it.has_held_effect || it.status === "held")).length;
  const hasReview = Boolean(review?.review_id);
  const hasNums = selectedNums.size > 0;
  const preview = ctx.inboxEffectPreview;
  const pg = review?.pagination || null;
  const curPage = pg?.page ?? 1;
  const totalPages = pg?.total_pages ?? (items.length ? 1 : 0);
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
      capabilityBanner(t, m, "CAPABILITY OFF", "Inbox extension is not enabled on this profile. Local project and task work remains available.", "disconnected")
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
          "Preview bound to exact review rows and target revisions (owner_proof=false). Not approved, not executed, and not verified — approve at the independent owner console."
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
    .when(items.length === 0 && inboxEnabled && !inboxNotice, el => el.child(
      div().p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border).text_size(m.text).text_color(t.dim)
        .child("No inbox items loaded. Click Open frozen inbox to freeze a review set from local Vault records.")
    ))
    .children(items.map((item, idx) => {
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

export function renderCalendarView(ctx, t, m) {
  const snap = ctx.snapshot || {};
  const events = ctx.calendarRows ?? normalizeItems(snap.calendar);
  const sources = Array.isArray(ctx.calendarSources) ? ctx.calendarSources : [];
  const enabledSources = ctx.enabledCalendarSources;
  const calNotice = typeof snap.health?.calendar === "string" ? snap.health.calendar : null;
  const calEnabled = hasCapability(snap, "calendar");
  const readOnly = !ctx.client.isConnected();
  const conflictCount = events.filter(ev => Boolean(ev.conflict)).length;

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Calendar",
      `${events.length} occurrences${conflictCount ? ` · ${conflictCount} conflicts` : ""} · mirrors ${ctx.calHideMirrors ? "hidden" : "shown"}`,
      h_flex().gap(6)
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
      capabilityBanner(t, m, "CAPABILITY OFF", "Calendar extension is not enabled on this profile.", "disconnected")
    ))
    .when(Boolean(calNotice) && !ctx.calendarRows, el => el.child(capabilityBanner(t, m, "CALENDAR HELD", calNotice, "held")))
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
    .children(events.map((ev, idx) => {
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
    }));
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
      .child(h_flex().gap(8).items_center()
        .child(div().w(24).text_size(11).text_color(t.dim).child(`#${rowNum}`))
        .child(div().px(5).rounded(4).bg(t.surface).text_size(11).font_semibold().text_color(t.accent).child(`P${priority}`))
        .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(title))
        .when(Boolean(due), el => el.child(div().px(5).rounded(4).bg(t.surface).text_size(10.5).text_color(t.muted).child(`due ${due}`)))
        .child(div().text_size(11).text_color(tone).child(`${sym} ${stateLabel(state)}`))
        .when(isClosed, el => el.child(pillButton(t, `task-reopen-${id}`, "Reopen", (_e, cx) => {
          cx.stop_propagation();
          ctx.reopenTask(rec, cx);
        }, { disabled: readOnly, hint: "Reopen task to Not started (task.save)" })))
        .when(!isClosed, el => el.child(pillButton(t, `task-focus-${id}`, "Focus", (_e, cx) => {
          cx.stop_propagation();
          ctx.pinFocusTask(rec, cx);
        }, { disabled: readOnly, hint: "Pin task to Today focus (focus.save)" })))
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
  const tasks = normalizeItems(snap.tasks);
  const filteredTasks = ctx.selectedProjectId
    ? tasks.filter(r => r.project_id === ctx.selectedProjectId)
    : tasks;

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(
      t, m, "Projects & Tasks",
      `${projects.length} projects · ${filteredTasks.length} tasks`,
      h_flex().gap(6)
        .when(Boolean(ctx.selectedProjectId), el => el.child(
          pillButton(t, "proj-clear", "All projects", (_e, cx) => ctx.selectProject(null, cx))
        ))
        .child(pillButton(t, "proj-new-task", "+ New draft", (_e, cx) => ctx.startNewTask(cx), { disabled: !ctx.selectedProjectId, hint: ctx.selectedProjectId ? "Draft a new task in selected project" : "Select a project first" }))
    ))
    .child(h_flex().gap(6).flex_wrap()
      .when(projects.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No projects in snapshot.")))
      .children(projects.map(p => {
        const pid = String(p.id ?? p.project_id ?? "");
        const label = String(p.data?.title ?? p.data?.name ?? p.name ?? pid);
        const folderless = !p.data?.workspace && !p.workspace;
        const active = ctx.selectedProjectId === pid;
        return pillButton(t, `proj-chip-${pid}`, folderless ? `${label} (knowledge-only)` : label, (_e, cx) => ctx.selectProject(pid, cx), { primary: active });
      })))
    .when(ctx.creatingTask && Boolean(ctx.selectedProjectId), el => el.child(
      renderTaskEditor(ctx, t, m, { id: ctx.taskDraft.id || "new-task", project_id: ctx.selectedProjectId, revision: null, data: ctx.taskDraft })
    ))
    .child(v_flex().gap(m.gap)
      .when(filteredTasks.length === 0, el => el.child(div().p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border).text_size(m.text).text_color(t.dim).child("No tasks for this filter.")))
      .children(filteredTasks.map((rec, idx) => renderTaskRow(ctx, t, m, rec, idx + 1))));
}

export function renderKnowledgeView(ctx, t, m) {
  const snap = ctx.snapshot || {};
  const projects = normalizeItems(snap.projects);
  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(t, m, "Knowledge & Files", "Local-first index · explicit provenance · read-only preview"))
    .child(v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("PROJECT INVENTORIES"))
      .when(projects.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No project inventories loaded.")))
      .children(projects.map(p => {
        const pid = String(p.id ?? p.project_id ?? "");
        const name = String(p.data?.title ?? p.data?.name ?? p.name ?? pid);
        const ws = p.data?.workspace ?? p.workspace ?? "Knowledge-only (no folder bound)";
        return h_flex().id(`know-${pid}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
          .child(div().text_size(m.text).font_medium().text_color(t.foreground).child(name))
          .child(div().flex_1().min_w(0).truncate().text_size(11).text_color(t.dim).child(String(ws)))
          .child(pillButton(t, `know-comp-${pid}`, "Open companion", (_e, cx) => ctx.openCompanionFor(pid, cx)));
      })));
}

export function renderWorkforceView(ctx, t, m, liveAgents) {
  const snap = ctx.snapshot || {};
  const workers = normalizeItems(snap.workers);
  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(t, m, "Workforce & Sessions", `${workers.length} runtime workers · ${liveAgents.length} Herdr agents`))
    .child(v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("RUNTIME WORKERS"))
      .when(workers.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No active runtime workers reported.")))
      .children(workers.map((w, i) =>
        h_flex().id(`wrk-${i}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
          .child(div().text_size(11).text_color(t.accent).child(String(w.state ?? w.data?.state ?? "unknown").toUpperCase()))
          .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(String(w.name ?? w.data?.name ?? w.id ?? "worker")))
          .child(div().text_size(11).text_color(t.dim).child(String(w.project_id ?? "unassigned")))
      )))
    .child(v_flex().gap(m.gap).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.muted).child("HERDR AGENTS (NATIVE TERMINALS)"))
      .when(liveAgents.length === 0, el => el.child(div().text_size(m.text).text_color(t.dim).child("No Herdr agents reporting status.")))
      .children(liveAgents.map(a =>
        h_flex().id(`hagent-${a.address}`).min_h(m.rowH).px(8).gap(8).items_center().rounded(6).bg(t.raised)
          .child(div().text_size(11).text_color(t[a.status] ?? t.muted).child(String(a.status).toUpperCase()))
          .child(div().flex_1().min_w(0).truncate().text_size(m.text).text_color(t.foreground).child(`${a.space_name} / ${a.tab_name}`))
          .child(div().text_size(11).text_color(t.dim).child(a.address))
      )));
}

export function renderHealthView(ctx, t, m) {
  const health = ctx.snapshot?.health ?? {};
  const extensions = Array.isArray(health.extensions) ? health.extensions : [];
  const services = health.services && typeof health.services === "object" ? Object.entries(health.services) : [];
  const heldNotices = ["inbox", "calendar", "plan"]
    .filter(k => typeof health[k] === "string" && health[k].trim())
    .map(k => ({ area: k.toUpperCase(), message: health[k] }));
  const conflicts = typeof health.conflicts === "number" ? health.conflicts : 0;
  const coverage = health.coverage ? formatHumanValue(health.coverage) : "unknown";

  return v_flex().w_full().gap(m.gap + 4)
    .child(sectionHeader(t, m, "System & Health", "Loopback mutual-secret session · no OS owner proof assumed"))
    .child(v_flex().gap(6).p(m.pad).rounded(8).bg(t.surface).border_1().border_color(t.border)
      .child(div().text_size(11.5).font_semibold().text_color(t.accent).child("SESSION BOUNDARY"))
      .child(div().text_size(m.text).text_color(t.foreground).child(`Status: ${ctx.client.status} · sequence=${ctx.client.sequence}`))
      .child(div().text_size(11.5).text_color(t.dim).child(`Runtime root: ${ctx.client.runtimeRoot}`))
      .child(div().text_size(11.5).text_color(t.dim).child(`Instance: ${ctx.client.instanceId ?? "unverified"} · coverage: ${coverage} · owner_proof=false`))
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
