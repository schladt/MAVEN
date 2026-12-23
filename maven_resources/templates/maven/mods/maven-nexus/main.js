// MAVEN // NEXUS native Herdr mod (top bar, collapsible unified sidebar, footer,
// and activity-specific workspace). Preserves ordinary Herdr spaces & native terminals.
// Zero per-repaint exec; OS helper ui-ticket runs only on connect/reconnect.

import { View, div } from "gpui-kit";
import { h_flex, v_flex, InputState, ScrollHandle } from "gpui-base";
import {
  agents,
  checking,
  layout,
  layoutOptions,
  nextCommand,
  props,
  run,
  setShared,
  shared,
  spaces,
  theme,
  window,
} from "herdr";
import { MavenClient, makeRequestId } from "./protocol.js";
import {
  ACTIVITIES,
  densityMetrics,
  normalizePriority,
  pillButton,
  renderCalendarView,
  renderDiscussBanner,
  renderHealthView,
  renderInboxView,
  renderKnowledgeView,
  renderProjectsView,
  renderTodayView,
  renderWorkforceView,
  statusBadge,
} from "./views.js";

const DRAFT_STORAGE_KEY = "maven.nexus.drafts.v1";

function findNode(node, id) {
  if (node?.id === id) return node;
  for (const child of node?.children ?? []) {
    const found = findNode(child, id);
    if (found) return found;
  }
  return null;
}

function loadDraftBackup() {
  try {
    const raw = localStorage.getItem(DRAFT_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
    }
  } catch {}
  return {};
}

function saveDraftBackup(obj) {
  if (checking()) return;
  try {
    localStorage.setItem(DRAFT_STORAGE_KEY, JSON.stringify(obj));
  } catch {}
}

export default class MavenNexus extends View {
  init(_props, cx) {
    const opts = props() ?? {};
    this.part = opts.part || "workspace";
    this.handle = cx.focus_handle();
    this.scroll = ScrollHandle.new();
    this.machineFilter = "all"; // all | local | remote | <machine>
    this.systemCollapsed = true;

    this.snapshot = null;
    this.selectedProjectId = null;
    this.selectedIds = new Set();
    this.selectedRows = new Map();
    this.selectedInboxNumbers = new Set();
    this.selectedInboxRecordIds = new Set();
    this.inboxReview = null;
    this.inboxPage = 1;
    this.inboxPageSize = 50;
    this.inboxTargetProjectId = null;
    this.inboxEffectPreview = null;
    this.calendarRows = null;
    this.calendarSources = [];
    this.enabledCalendarSources = null;
    this.calHideMirrors = true;
    this.calIncludeHidden = false;
    this.focusItems = [];
    this.pinnedIds = new Set();
    this.editingTaskId = null;
    this.creatingTask = false;
    this.savingTask = false;
    this.pendingMutationReqId = null;
    this.statusNotice = null;
    this.discussPreview = null;
    this.discussHandoff = null;
    this.pausedForHidden = false;
    this._fresh = false;
    this.reconnectDelayMs = 1500;

    const saved = loadDraftBackup();
    this.taskDraft = saved.taskDraft || { id: "", title: "", priority: 3, state: "open", due: "", blocker_note: "", blocked_by: [] };
    this.taskDraft.priority = normalizePriority(this.taskDraft.priority);
    if (!this.taskDraft.state) this.taskDraft.state = "open";
    if (!Array.isArray(this.taskDraft.blocked_by)) this.taskDraft.blocked_by = [];
    if (Array.isArray(saved.pinnedIds)) this.pinnedIds = new Set(saved.pinnedIds);
    this._bindTaskInputs();

    this.client = new MavenClient({
      runtimeRoot: opts.runtimeRoot,
      helperBin: opts.helperBin,
      scope: "ui.read_write",
      onState: () => {
        this._fresh = false;
        this._dirty = true;
      },
      onEvent: (ev) => {
        if (ev.kind === "gap" || ev.kind === "changed") this._needsReload = true;
      },
    });

    if (checking()) return;

    // Listen to palette / key commands for this mod.
    cx.spawn(async (innerCx) => {
      for (;;) {
        const cmd = await nextCommand();
        if (cmd === "focus") {
          this.handle.focus();
        } else if (cmd === "refresh") {
          this.refreshSnapshot(innerCx);
        } else if (cmd.startsWith("activity-")) {
          const next = cmd.slice("activity-".length);
          if (ACTIVITIES.some(a => a.id === next)) {
            this.setActivity(next, innerCx);
          }
        }
        innerCx.notify();
      }
    });

    // Only the workspace instance owns the live WebSocket session (avoid duplicate connections).
    if (this.part === "workspace") {
      this._startSession(cx);
      cx.timer.every(500, (innerCx) => this._tick(innerCx));
    }
  }

  async close() {
    for (const inp of [this.taskTitleInput, this.taskDueInput, this.taskBlockerInput]) {
      if (inp) {
        try { inp.release(); } catch {}
      }
    }
    if (this.client) {
      await this.client.close();
    }
  }

  _bindTaskInputs() {
    this.taskTitleInput = InputState.new({ value: String(this.taskDraft.title || "") });
    this.taskTitleInput.on("change", (_e, innerCx) => {
      this.taskDraft.title = this.taskTitleInput.value();
      this._persistLocalDraft();
      innerCx.notify();
    });
    this.taskDueInput = InputState.new({ value: String(this.taskDraft.due || "") });
    this.taskDueInput.on("change", (_e, innerCx) => {
      this.taskDraft.due = this.taskDueInput.value();
      this._persistLocalDraft();
      innerCx.notify();
    });
    this.taskBlockerInput = InputState.new({ value: String(this.taskDraft.blocker_note || "") });
    this.taskBlockerInput.on("change", (_e, innerCx) => {
      this.taskDraft.blocker_note = this.taskBlockerInput.value();
      this._persistLocalDraft();
      innerCx.notify();
    });
  }

  _persistLocalDraft() {
    saveDraftBackup({
      taskDraft: this.taskDraft,
      pinnedIds: [...this.pinnedIds],
    });
  }

  currentActivity() {
    const val = shared("maven.nexus.activity");
    return ACTIVITIES.some(a => a.id === val) ? val : "today";
  }

  setActivity(activityId, cx) {
    setShared("maven.nexus.activity", activityId);
    if (this.part === "workspace" && this.client.isConnected()) {
      cx.spawn(async (innerCx) => {
        try {
          await this.client.request("ui.state.save", {
            view_id: "nexus",
            activity: activityId,
            project_id: this.selectedProjectId,
            pinned_ids: [...this.pinnedIds],
          });
        } catch {}
        innerCx.notify();
      });
    }
    cx.notify();
  }

  _startSession(cx) {
    if (this.client.status === "connecting") return;
    this._nextReconnectAt = Date.now() + this.reconnectDelayMs;
    this.reconnectDelayMs = Math.min(this.reconnectDelayMs * 2, 15000);
    cx.spawn(async (innerCx) => {
      const activity = this.currentActivity();
      await this.client.connect(ACTIVITIES.find(a => a.id === activity).projections);
      if (this.client.isConnected()) {
        this.reconnectDelayMs = 1500;
        this._nextReconnectAt = 0;
        this._subscribed = activity;
        await this._loadInitial(innerCx);
      }
      innerCx.notify();
    });
  }

  async _loadInitial(cx) {
    const session = this.client.sessionId;
    try {
      const snap = await this.client.request("view.snapshot", {});
      if (session !== this.client.sessionId) return;
      this.snapshot = snap;
      this._fresh = true;
      if (typeof snap?.sequence === "number") this.client.sequence = Math.max(this.client.sequence, snap.sequence);
      this.statusNotice = null;
      try {
        const focusRes = await this.client.request("focus.list", {});
        this.focusItems = Array.isArray(focusRes?.items) ? focusRes.items : [];
      } catch {}
      if (Array.isArray(snap?.health?.extensions) && snap.health.extensions.includes("calendar")) {
        await this._fetchCalendarData();
      }
      if (this.pendingMutationReqId) {
        const outcome = await this.client.recoverOutcome(this.pendingMutationReqId);
        if (outcome?.found) {
          this.statusNotice = `Recovered outcome for ${this.pendingMutationReqId} (ok=${outcome.ok})`;
          this.pendingMutationReqId = null;
        }
      }
    } catch (err) {
      if (session !== this.client.sessionId) return;
      this._fresh = false;
      this.statusNotice = `Snapshot error: ${String(err?.message ?? err)}`;
    }
    cx.notify();
  }

  _tick(cx) {
    if (this._dirty) {
      this._dirty = false;
      cx.notify();
    }
    // Coalesce invalidations while covered. A foreground snapshot is required
    // even if a gap event was missed while the OS suspended the window.
    if (window()?.visible === false) {
      this.pausedForHidden = true;
      this._fresh = false;
      return;
    }
    if (this.pausedForHidden) {
      this.pausedForHidden = false;
      this._nextReconnectAt = 0;
      this._needsReload = true;
    }
    if (!this.client.isConnected()) {
      if (!(this._nextReconnectAt > Date.now())) this._startSession(cx);
      return;
    }
    // The nav and workspace are separate mod instances. Only the workspace
    // owns a socket, so observe the shared activity here, not only on click.
    const activity = this.currentActivity();
    if (this._subscribed !== activity) {
      this._subscribed = activity;
      this._fresh = false;
      this._needsReload = false;
      cx.spawn(async (innerCx) => {
        try {
          await this.client.subscribe(ACTIVITIES.find(a => a.id === activity).projections);
          if (activity === this.currentActivity()) await this._loadInitial(innerCx);
        } catch (err) {
          this._subscribed = null;
          this.statusNotice = `Subscription error: ${String(err?.message ?? err)}`;
          innerCx.notify();
        }
      });
    } else if (this._needsReload) {
      this._needsReload = false;
      this.refreshSnapshot(cx);
    }
  }

  refreshSnapshot(cx) {
    if (!this.client.isConnected()) {
      this._startSession(cx);
      return;
    }
    cx.spawn(async (innerCx) => {
      await this._loadInitial(innerCx);
    });
  }

  toggleSelect(id, rowNum, cx) {
    if (this.selectedIds.has(id)) {
      this.selectedIds.delete(id);
      this.selectedRows.delete(id);
    } else {
      this.selectedIds.add(id);
      this.selectedRows.set(id, rowNum);
    }
    this.discussPreview = null;
    cx.notify();
  }

  pinSelection(cx) {
    for (const id of this.selectedIds) this.pinnedIds.add(id);
    this._persistLocalDraft();
    if (this.client.isConnected()) {
      cx.spawn(async (innerCx) => {
        try {
          await this.client.request("ui.state.save", {
            view_id: "nexus",
            pinned_ids: [...this.pinnedIds],
            selection: [...this.selectedIds].map(id => ({ id, row: this.selectedRows.get(id) ?? null })),
          });
        } catch {}
        innerCx.notify();
      });
    }
    cx.notify();
  }

  selectProject(pid, cx) {
    this.selectedProjectId = pid;
    this.creatingTask = false;
    cx.notify();
  }

  openCompanionFor(pid, cx) {
    setShared("maven.companion.selected_project", pid);
    run("layout.show", { id: "companion" });
    cx.notify();
  }

  toggleEditTask(rec, cx) {
    if (this.editingTaskId === rec.id) {
      this.editingTaskId = null;
      this.creatingTask = false;
    } else {
      this.editingTaskId = rec.id;
      this.creatingTask = false;
      this.taskDraft = {
        id: rec.id,
        title: String(rec.data?.title ?? rec.title ?? rec.id),
        priority: normalizePriority(rec.data?.priority ?? rec.priority),
        state: String(rec.state ?? rec.data?.state ?? "open"),
        due: String(rec.data?.due ?? ""),
        blocker_note: String(rec.data?.blocker_note ?? ""),
        blocked_by: Array.isArray(rec.data?.blocked_by) ? [...rec.data.blocked_by] : [],
      };
      this._bindTaskInputs();
      this._persistLocalDraft();
    }
    cx.notify();
  }

  startNewTask(cx) {
    this.editingTaskId = null;
    this.creatingTask = true;
    const id = `task-${Date.now().toString(36)}`;
    this.taskDraft = { id, title: "", priority: 3, state: "open", due: "", blocker_note: "", blocked_by: [] };
    this._bindTaskInputs();
    this._persistLocalDraft();
    cx.notify();
  }

  toggleDraftBlocker(depId, cx) {
    const cur = new Set(Array.isArray(this.taskDraft.blocked_by) ? this.taskDraft.blocked_by : []);
    if (cur.has(depId)) cur.delete(depId);
    else cur.add(depId);
    this.taskDraft.blocked_by = [...cur];
    if (this.taskDraft.blocked_by.length > 0 && this.taskDraft.state === "open") {
      this.taskDraft.state = "blocked";
    }
    this._persistLocalDraft();
    cx.notify();
  }

  reopenTask(rec, cx) {
    if (!this.client.isConnected() || this.savingTask) return;
    const reqId = makeRequestId("reopen");
    this.pendingMutationReqId = reqId;
    this.savingTask = true;
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("task.save", {
          project_id: rec.project_id,
          id: rec.id,
          data: { ...(rec.data || {}), state: "open" },
          expected: rec.revision ?? null,
          request_id: reqId,
        });
        this.pendingMutationReqId = null;
        this.statusNotice = `Reopened task ${rec.id}`;
        await this._loadInitial(innerCx);
      } catch (err) {
        this.statusNotice = `Reopen rejected: ${String(err?.message ?? err)}`;
      }
      this.savingTask = false;
      innerCx.notify();
    });
  }

  pinFocusTask(rec, cx) {
    if (!this.client.isConnected()) return;
    const reqId = makeRequestId("focus");
    const focusId = `focus-${rec.id}`;
    const existing = (this.focusItems || []).find(f => f.id === focusId && f.project_id === rec.project_id);
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("focus.save", {
          project_id: rec.project_id,
          id: focusId,
          data: { ...(existing?.data || {}), task: rec.id, title: String(rec.data?.title ?? rec.id), active: true },
          expected: existing?.revision ?? null,
          request_id: reqId,
        });
        this.statusNotice = `Pinned ${rec.data?.title ?? rec.id} to Focus`;
        await this._loadInitial(innerCx);
      } catch (err) {
        this.statusNotice = `Focus pin rejected: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  unpinFocusTask(focusRec, cx) {
    if (!this.client.isConnected() || !focusRec?.id) return;
    const reqId = makeRequestId("unpin");
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("focus.save", {
          project_id: focusRec.project_id,
          id: focusRec.id,
          data: { ...(focusRec.data || {}), active: false },
          expected: focusRec.revision ?? null,
          request_id: reqId,
        });
        this.statusNotice = `Unpinned ${focusRec.data?.title ?? focusRec.id} from Focus`;
        await this._loadInitial(innerCx);
      } catch (err) {
        this.statusNotice = `Focus unpin rejected: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  toggleInboxRow(recordId, rowNumStr, cx) {
    if (this.selectedInboxNumbers.has(rowNumStr)) {
      this.selectedInboxNumbers.delete(rowNumStr);
      this.selectedInboxRecordIds.delete(recordId);
      this.selectedIds.delete(recordId);
      this.selectedRows.delete(recordId);
    } else {
      this.selectedInboxNumbers.add(rowNumStr);
      this.selectedInboxRecordIds.add(recordId);
      this.selectedIds.add(recordId);
      this.selectedRows.set(recordId, Number(rowNumStr) || null);
    }
    this.discussPreview = null;
    cx.notify();
  }

  clearInboxSelection(cx) {
    this.selectedInboxNumbers.clear();
    this.selectedInboxRecordIds.clear();
    this.selectedIds.clear();
    this.selectedRows.clear();
    cx.notify();
  }

  setInboxTargetProject(pid, cx) {
    this.inboxTargetProjectId = this.inboxTargetProjectId === pid ? null : pid;
    cx.notify();
  }

  openFrozenInbox(cx) {
    if (!this.client.isConnected()) return;
    const args = { page: this.inboxPage, page_size: this.inboxPageSize };
    if (this.inboxReview?.review_id) args.review_id = this.inboxReview.review_id;
    cx.spawn(async (innerCx) => {
      try {
        this.inboxReview = await this.client.request("inbox.open", args);
        this.inboxPage = this.inboxReview?.pagination?.page ?? this.inboxPage;
        this.statusNotice = `Frozen inbox ${this.inboxReview.review_id} (${(this.inboxReview.rows || this.inboxReview.items || []).length} rows on page ${this.inboxPage})`;
      } catch (err) {
        this.statusNotice = `Inbox open rejected: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  goInboxPage(pageNum, cx) {
    if (!this.client.isConnected() || !this.inboxReview?.review_id || pageNum < 1) return;
    const reviewId = this.inboxReview.review_id;
    cx.spawn(async (innerCx) => {
      try {
        this.inboxReview = await this.client.request("inbox.open", {
          review_id: reviewId,
          page: pageNum,
          page_size: this.inboxPageSize,
        });
        this.inboxPage = this.inboxReview?.pagination?.page ?? pageNum;
        this.statusNotice = `Frozen inbox ${reviewId} · page ${this.inboxPage}`;
      } catch (err) {
        this.statusNotice = `Page navigation failed: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  previewInboxDiscuss(cx) {
    // Global Inbox rows route exclusively to verified Nexus leader using actual review_id|row.key record IDs.
    if (!this.client.isConnected()) return;
    const ids = this.selectedInboxRecordIds.size ? [...this.selectedInboxRecordIds] : [...this.pinnedIds];
    if (!ids.length) return;
    cx.spawn(async (innerCx) => {
      try {
        this.discussPreview = await this.client.request("ui.discuss.preview", {
          target_kind: "nexus",
          project_id: null,
          selection_ids: ids,
          view_id: "nexus",
        });
        this.discussHandoff = null;
      } catch (err) {
        this.statusNotice = `Inbox discuss preview failed: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  applyInboxDecision(patch, cx) {
    if (!this.client.isConnected() || !this.inboxReview?.review_id || this.selectedInboxNumbers.size === 0) return;
    const reviewId = this.inboxReview.review_id;
    const numbers = [...this.selectedInboxNumbers];
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("inbox.decide", {
          review_id: reviewId,
          numbers,
          ...patch,
          request_id: makeRequestId("decide"),
        });
        this.inboxReview = await this.client.request("inbox.open", { review_id: reviewId, page: this.inboxPage, page_size: this.inboxPageSize });
        this.inboxEffectPreview = null;
        this.statusNotice = `Staged decision for row(s) ${numbers.map(n => `#${n}`).join(", ")}`;
      } catch (err) {
        this.statusNotice = `Decision rejected: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  previewInboxEffects(cx) {
    if (!this.client.isConnected() || !this.inboxReview?.review_id) return;
    const args = { review_id: this.inboxReview.review_id };
    if (this.selectedInboxNumbers.size > 0) args.numbers = [...this.selectedInboxNumbers];
    cx.spawn(async (innerCx) => {
      try {
        this.inboxEffectPreview = await this.client.request("inbox.preview", args);
        this.statusNotice = null;
      } catch (err) {
        this.statusNotice = `Inbox preview failed: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  clearInboxPreview(cx) {
    this.inboxEffectPreview = null;
    cx.notify();
  }

  async _fetchCalendarData() {
    try {
      const srcRes = await this.client.request("calendar.source.list", {});
      this.calendarSources = Array.isArray(srcRes?.sources) ? srcRes.sources : (Array.isArray(srcRes?.items) ? srcRes.items : []);
    } catch {}
    try {
      const args = { hide_mirrors: this.calHideMirrors, include_hidden: this.calIncludeHidden };
      if (this.enabledCalendarSources) args.source_ids = [...this.enabledCalendarSources];
      const calRes = await this.client.request("calendar.list", args);
      this.calendarRows = Array.isArray(calRes?.rows) ? calRes.rows : (Array.isArray(calRes?.events) ? calRes.events : []);
      if (!this.calendarSources.length && Array.isArray(calRes?.calendars)) {
        this.calendarSources = calRes.calendars;
      }
    } catch {}
  }

  loadCalendarView(cx) {
    if (!this.client.isConnected()) return;
    cx.spawn(async (innerCx) => {
      await this._fetchCalendarData();
      innerCx.notify();
    });
  }

  toggleCalendarOption(opt, cx) {
    if (opt === "hide_mirrors") this.calHideMirrors = !this.calHideMirrors;
    if (opt === "include_hidden") this.calIncludeHidden = !this.calIncludeHidden;
    this.loadCalendarView(cx);
    cx.notify();
  }

  toggleCalendarSource(sourceId, cx) {
    if (!this.enabledCalendarSources) {
      this.enabledCalendarSources = new Set(this.calendarSources.map(s => String(s.source_id ?? s.id ?? "")));
    }
    if (this.enabledCalendarSources.has(sourceId)) this.enabledCalendarSources.delete(sourceId);
    else this.enabledCalendarSources.add(sourceId);
    this.loadCalendarView(cx);
    cx.notify();
  }

  setDraftField(field, value, cx) {
    this.taskDraft[field] = value;
    this._persistLocalDraft();
    cx.notify();
  }

  saveEditedTask(rec, cx) {
    if (!this.client.isConnected() || this.savingTask) return;
    const reqId = makeRequestId("task");
    this.pendingMutationReqId = reqId;
    this.savingTask = true;
    this.statusNotice = null;
    const nextData = {
      ...(rec.data || {}),
      title: this.taskDraft.title.trim() || rec.id,
      priority: normalizePriority(this.taskDraft.priority),
      state: this.taskDraft.state || "open",
    };
    const dueStr = String(this.taskDraft.due || "").trim();
    if (dueStr) nextData.due = dueStr;
    else delete nextData.due;
    const blockerStr = String(this.taskDraft.blocker_note || "").trim();
    if (blockerStr) nextData.blocker_note = blockerStr;
    else delete nextData.blocker_note;
    if (Array.isArray(this.taskDraft.blocked_by) && this.taskDraft.blocked_by.length) {
      nextData.blocked_by = [...this.taskDraft.blocked_by];
    } else {
      delete nextData.blocked_by;
    }
    const payload = {
      project_id: rec.project_id || this.selectedProjectId,
      id: rec.id,
      data: nextData,
      expected: rec.revision ?? null,
      request_id: reqId,
    };
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("task.save", payload);
        this.pendingMutationReqId = null;
        this.editingTaskId = null;
        this.creatingTask = false;
        this.statusNotice = `Saved task ${payload.id}`;
        await this._loadInitial(innerCx);
      } catch (err) {
        this.statusNotice = `Save rejected: ${String(err?.message ?? err)}`;
      }
      this.savingTask = false;
      innerCx.notify();
    });
  }

  recoverPendingOutcome(cx) {
    if (!this.pendingMutationReqId || !this.client.isConnected()) return;
    const reqId = this.pendingMutationReqId;
    cx.spawn(async (innerCx) => {
      try {
        const res = await this.client.recoverOutcome(reqId);
        if (res?.found) {
          this.statusNotice = `Outcome ${reqId}: ${res.ok ? "committed" : "rejected"}`;
          this.pendingMutationReqId = null;
          await this._loadInitial(innerCx);
        } else {
          this.statusNotice = `Outcome ${reqId}: not found (safe to review before retrying)`;
        }
      } catch (err) {
        this.statusNotice = `Outcome lookup failed: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  previewDiscuss(targetKind, projectId, cx) {
    if (!this.client.isConnected()) return;
    const ids = this.pinnedIds.size ? [...this.pinnedIds] : [...this.selectedIds];
    const rowMap = {};
    for (const id of ids) {
      const r = this.selectedRows.get(id);
      if (Number.isInteger(r) && r >= 1) rowMap[id] = r;
    }
    cx.spawn(async (innerCx) => {
      try {
        this.discussPreview = await this.client.request("ui.discuss.preview", {
          target_kind: targetKind,
          project_id: projectId,
          selection_ids: ids,
          row_numbers: rowMap,
          view_id: "nexus",
        });
        this.discussHandoff = null;
      } catch (err) {
        this.statusNotice = `Discuss preview failed: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  confirmDiscuss(cx) {
    if (!this.client.isConnected() || !this.discussPreview) return;
    const p = this.discussPreview;
    const rowMap = {};
    for (const item of p.selection || []) {
      if (item && typeof item.id === "string" && Number.isInteger(item.row)) rowMap[item.id] = item.row;
    }
    cx.spawn(async (innerCx) => {
      try {
        this.discussHandoff = await this.client.request("ui.discuss.request", {
          request_id: makeRequestId("disc"),
          target_kind: p.target_kind,
          project_id: p.project_id,
          selection_ids: p.selection_ids,
          row_numbers: rowMap,
          note: p.note || "",
          expected_preview_digest: p.preview_digest,
        });
      } catch (err) {
        this.statusNotice = `Discuss handoff rejected: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  clearDiscuss(cx) {
    this.discussPreview = null;
    this.discussHandoff = null;
    cx.notify();
  }

  toggleSidebar() {
    const root = layout();
    const sidebar = findNode(root, "sidebar");
    const mode = layoutOptions().sidebar_button || "rail";
    if (mode === "hide") {
      run("layout.toggle", { id: "sidebar" });
      return;
    }
    const width = sidebar?.size?.px ?? 268;
    run("layout.resize", { id: "sidebar", px: width < 140 ? 268 : 54 });
  }

  renderTop(t, narrow) {
    const mac = window()?.platform === "macos" && !window()?.fullscreen;
    return h_flex().size_full().pt(10).px(narrow ? 6 : 12).items_center()
      .justify_between()
      .when(mac && !narrow, el => el.pl(74))
      .when(!narrow, el => el.child(
        div().text_size(12).font_semibold().text_color(t.accent).truncate().child("MAVEN // NEXUS")
      ))
      .child(pillButton(t, "nx-sidebar-toggle", narrow ? "»" : "«", () => this.toggleSidebar(), {
        hint: narrow ? "Expand sidebar" : "Collapse sidebar",
      }));
  }

  renderNav(t, narrow) {
    const active = this.currentActivity();
    const allSpaces = spaces();
    const allAgents = agents();
    const filteredAgents = allAgents.filter(a => {
      const sp = allSpaces.find(s => s.id === a.space);
      const isRemote = Boolean(sp?.machine);
      if (this.machineFilter === "local") return !isRemote;
      if (this.machineFilter === "remote") return isRemote;
      return true;
    });

    const mainActs = ACTIVITIES.slice(0, 6);
    const sysActs = ACTIVITIES.slice(6);

    return v_flex().id("nx-nav").size_full().min_h(0).px(narrow ? 4 : 8).py(6).gap(6)
      .overflow_y_scrollbar().mode("hover").track_scroll(this.scroll)
      .when(!narrow, el => el.child(div().px(6).text_size(10.5).font_semibold().text_color(t.dim).child("NEXUS")))
      .children(mainActs.map(act => {
        const isAct = active === act.id;
        return h_flex().id(`nav-${act.id}`).h(28).px(narrow ? 0 : 8).gap(8).items_center()
          .when(narrow, el => el.justify_center())
          .rounded(6).when(isAct, el => el.bg(t.selected))
          .text_color(isAct ? t.accent : t.muted)
          .hover(s => s.bg(t.hover).text_color(t.foreground)).cursor_pointer()
          .tooltip(act.label)
          .on_click((_e, cx) => this.setActivity(act.id, cx))
          .child(div().text_size(12).child(act.glyph))
          .when(!narrow, el => el.child(div().flex_1().min_w(0).truncate().text_size(12.5).child(act.label)));
      }))
      .when(!narrow, el => el.child(
        h_flex().id("nav-sys-toggle").h(24).px(6).mt(4).items_center().justify_between()
          .text_size(10.5).font_semibold().text_color(t.dim).cursor_pointer()
          .on_click((_e, cx) => { this.systemCollapsed = !this.systemCollapsed; cx.notify(); })
          .child("SYSTEM & OPS")
          .child(this.systemCollapsed ? "+" : "−")
      ))
      .when(!this.systemCollapsed || narrow, el => el.children(sysActs.map(act => {
        const isAct = active === act.id;
        return h_flex().id(`nav-${act.id}`).h(26).px(narrow ? 0 : 8).gap(8).items_center()
          .when(narrow, el => el.justify_center())
          .rounded(6).when(isAct, el => el.bg(t.selected))
          .text_color(isAct ? t.accent : t.muted)
          .hover(s => s.bg(t.hover).text_color(t.foreground)).cursor_pointer()
          .tooltip(act.label)
          .on_click((_e, cx) => this.setActivity(act.id, cx))
          .child(div().text_size(12).child(act.glyph))
          .when(!narrow, el => el.child(div().flex_1().min_w(0).truncate().text_size(12).child(act.label)));
      })))
      .when(!narrow, el => el.child(div().h(1).my(4).bg(t.border)))
      .when(!narrow, el => el.child(
        h_flex().px(6).items_center().justify_between()
          .child(div().text_size(10.5).font_semibold().text_color(t.dim).child(`SPACES (${allSpaces.length})`))
          .child(div().id("nx-new-space").px(5).rounded(4).text_size(12).text_color(t.dim)
            .hover(s => s.bg(t.hover).text_color(t.foreground)).cursor_pointer()
            .tooltip("New Herdr space").on_click(() => run("space.new")).child("+"))
      ))
      .children(allSpaces.map(sp =>
        h_flex().id(`nx-space-${sp.id}`).h(26).px(narrow ? 0 : 8).gap(7).items_center()
          .when(narrow, el => el.justify_center())
          .rounded(6).when(sp.active, el => el.bg(t.raised))
          .text_color(sp.active ? t.foreground : t.muted)
          .hover(s => s.bg(t.hover).text_color(t.foreground)).cursor_pointer()
          .tooltip(sp.machine ? `${sp.name} (${sp.machine})` : sp.name)
          .on_click(() => run("space.select", { id: sp.id }))
          .child(div().text_size(11).text_color(sp.active ? t.accent : t.dim).child(sp.machine ? "◇" : "●"))
          .when(!narrow, el => el.child(div().flex_1().min_w(0).truncate().text_size(12).child(sp.name)))
          .when(!narrow && Boolean(sp.machine), el => el.child(div().text_size(10).text_color(t.dim).child(sp.machine)))
      ))
      .when(!narrow, el => el.child(div().h(1).my(4).bg(t.border)))
      .when(!narrow, el => el.child(
        h_flex().px(6).items_center().justify_between()
          .child(div().text_size(10.5).font_semibold().text_color(t.dim).child(`AGENTS (${filteredAgents.length})`))
          .child(h_flex().gap(3).children(["all", "local", "remote"].map(f =>
            div().id(`mf-${f}`).px(4).rounded(4).text_size(10)
              .when(this.machineFilter === f, el => el.bg(t.selected))
              .text_color(this.machineFilter === f ? t.accent : t.dim)
              .cursor_pointer().on_click((_e, cx) => { this.machineFilter = f; cx.notify(); }).child(f)
          )))
      ))
      .when(!narrow, el => el.children(filteredAgents.slice(0, 12).map(a =>
        h_flex().id(`nx-ag-${a.address}`).h(24).px(8).gap(6).items_center().rounded(5)
          .text_color(t.muted).hover(s => s.bg(t.hover).text_color(t.foreground)).cursor_pointer()
          .on_click(() => run("agent.focus", { terminal: a.address }))
          .child(div().text_size(10).text_color(t[a.status] ?? t.dim).child("●"))
          .child(div().flex_1().min_w(0).truncate().text_size(11.5).child(`${a.space_name}: ${a.tab_name}`))
          .child(div().text_size(10).text_color(t.dim).child(a.status))
      )));
  }

  renderFooter(t, narrow) {
    return h_flex().size_full().px(narrow ? 4 : 10).items_center().justify_between()
      .border_t(1).border_color(t.border)
      .when(!narrow, el => el.child(div().text_size(11).text_color(t.dim).child("Local Runtime")))
      .child(h_flex().gap(6)
        .child(pillButton(t, "nx-foot-comp", narrow ? "◫" : "Companion", () => run("layout.toggle", { id: "companion" }), { hint: "Toggle project companion" }))
        .when(!narrow, el => el.child(pillButton(t, "nx-foot-pal", "⌘", () => run("app.palette"), { hint: "Open command palette" }))));
  }

  renderWorkspace(t) {
    const density = layoutOptions().density || "comfortable";
    const m = densityMetrics(density);
    const activity = this.currentActivity();
    const liveAgents = agents();
    const discussBanner = renderDiscussBanner(this, t, m);

    let body;
    switch (activity) {
      case "inbox": body = renderInboxView(this, t, m); break;
      case "calendar": body = renderCalendarView(this, t, m); break;
      case "projects": body = renderProjectsView(this, t, m); break;
      case "knowledge": body = renderKnowledgeView(this, t, m); break;
      case "workforce": body = renderWorkforceView(this, t, m, liveAgents); break;
      case "health": body = renderHealthView(this, t, m); break;
      default: body = renderTodayView(this, t, m); break;
    }

    return v_flex().id("nx-workspace").track_focus(this.handle)
      .on_key_down((e, cx) => {
        if (e.key === "r" && e.modifiers?.control) { this.refreshSnapshot(cx); cx.stop_propagation(); }
        if (e.key === "escape" && this.editingTaskId) { this.editingTaskId = null; cx.notify(); cx.stop_propagation(); }
      })
      .size_full().min_h(0).bg(t.background).text_color(t.foreground)
      .child(h_flex().h(40).flex_none().px(m.pad).gap(8).items_center().justify_between()
        .bg(t.chrome).border_b(1).border_color(t.border)
        .child(h_flex().gap(8).items_center()
          .child(div().text_size(12.5).font_semibold().text_color(t.accent).child("MAVEN // NEXUS"))
          .child(this.client.isConnected() && (!this._fresh || this._needsReload || this._subscribed !== activity)
            ? statusBadge(t, "partial", "REFRESHING")
            : statusBadge(t, this.client.status)))
        .child(h_flex().gap(6).items_center()
          .child(pillButton(t, "nx-refresh", "Refresh", (_e, cx) => this.refreshSnapshot(cx)))
          .child(pillButton(t, "nx-focus-term", "Focus terminal", () => run("pane.go", { direction: "left" }), { hint: "Return focus to native terminal pane" }))))
      .when(Boolean(this.statusNotice), el => el.child(
        h_flex().px(m.pad).py(5).bg(t.raised).border_b(1).border_color(t.border).justify_between().items_center()
          .child(div().text_size(11.5).text_color(t.foreground).child(this.statusNotice))
          .child(pillButton(t, "nx-notice-dismiss", "×", (_e, cx) => { this.statusNotice = null; cx.notify(); }))
      ))
      .child(v_flex().id("nx-ws-scroll").flex_1().min_h(0).p(m.pad).gap(m.gap + 2)
        .overflow_y_scrollbar().mode("hover")
        .when(Boolean(discussBanner), el => el.child(discussBanner))
        .child(body));
  }

  render() {
    const t = theme();
    const root = layout();
    const sidebar = findNode(root, "sidebar");
    const narrow = (sidebar?.size?.px ?? 268) < 140;
    if (this.part === "top") return this.renderTop(t, narrow);
    if (this.part === "nav") return this.renderNav(t, narrow);
    if (this.part === "foot") return this.renderFooter(t, narrow);
    return this.renderWorkspace(t);
  }
}
