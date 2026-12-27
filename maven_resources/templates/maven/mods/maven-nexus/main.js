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
  renderActivityView,
  renderCalendarView,
  renderDiscussBanner,
  renderHealthView,
  renderInboxView,
  renderKnowledgeView,
  renderMachinesView,
  renderProjectsView,
  renderSettingsView,
  renderTodayView,
  renderWorkforceView,
  statusBadge,
  summarizeTransportProgress,
} from "./views.js";

const DRAFT_STORAGE_KEY = "maven.nexus.drafts.v1";
const SNAPSHOT_COALESCE_MS = 5000;
const LIGHT_COALESCE_MS = 1500;

function visibleForActivity(activity) {
  if (activity === "today") return ["plan", "calendar"];
  if (activity === "inbox") return ["inbox"];
  if (activity === "calendar") return ["calendar"];
  return [];
}

function findNode(node, id) {
  if (node?.id === id) return node;
  for (const child of node?.children ?? []) {
    const found = findNode(child, id);
    if (found) return found;
  }
  return null;
}

function canShowWorkspace() {
  return layoutOptions().nexus_panel !== "hidden" && findNode(layout(), "nexus-workspace")?.hidden;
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

function makeUuidV4() {
  const bytes = new Uint8Array(16);
  for (let i = 0; i < 16; i++) bytes[i] = Math.floor(Math.random() * 256);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = [...bytes].map(b => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function todayIsoDate() {
  return new Date().toISOString().slice(0, 10);
}

function shiftIsoDate(isoDate, deltaDays) {
  const base = isoDate ? new Date(`${isoDate}T00:00:00Z`) : new Date();
  if (Number.isNaN(base.getTime())) return todayIsoDate();
  base.setUTCDate(base.getUTCDate() + deltaDays);
  return base.toISOString().slice(0, 10);
}

function computeLocalUndoDiff(target, beforeRev, afterRev, currentRev) {
  const a = beforeRev?.data || {};
  const b = afterRev?.data || {};
  const cur = currentRev?.data || b;
  const keys = [...new Set([...Object.keys(a), ...Object.keys(b)])].sort();
  const restore = [];
  const held = [];
  for (const k of keys) {
    if (JSON.stringify(a[k]) === JSON.stringify(b[k])) continue;
    if (["_scope", "moved_to", "origin"].includes(k) || JSON.stringify(cur[k]) !== JSON.stringify(b[k])) {
      held.push(k);
    } else {
      restore.push(k);
    }
  }
  return {
    project_id: target.project_id,
    kind: target.kind,
    id: target.id,
    before: beforeRev.revision,
    after: afterRev.revision,
    expected: currentRev?.revision || afterRev.revision,
    restore,
    held,
    preview: null,
  };
}

export default class MavenNexus extends View {
  init(_props, cx) {
    const opts = props() ?? {};
    this.part = opts.part || "workspace";
    this.handle = cx.focus_handle();
    this.scroll = ScrollHandle.new();
    this.wsScroll = ScrollHandle.new();
    this.wsScrolls = Object.fromEntries(ACTIVITIES.map(a => [a.id, ScrollHandle.new()]));
    this.machineFilter = "all"; // all | local | remote
    this.systemCollapsed = false;

    this.snapshot = null;
    this.snapshotCount = 0;
    this.lastSnapshotBytes = 0;
    this._loadedVisible = new Set();
    this._refreshInFlight = false;
    this._lastSnapshotAt = 0;
    this._lastLightRefreshAt = 0;
    this.minSnapshotIntervalMs = SNAPSHOT_COALESCE_MS;
    this.minLightRefreshIntervalMs = LIGHT_COALESCE_MS;
    this._needsSnapshot = false;
    this._needsLightReload = false;
    this._forceNextRefresh = false;
    this._pendingProjections = new Set();

    this.selectedProjectId = null;
    this.selectedIds = new Set();
    this.selectedRows = new Map();
    this.selectedInboxNumbers = new Set();
    this.selectedInboxRecordIds = new Set();
    this.inboxReview = null;
    this.inboxPage = 1;
    this.inboxPageSize = 50;
    this.inboxFilter = "all";
    this.inboxMoveFolder = "";
    this.inboxRules = [];
    this.inboxTargetProjectId = null;
    this.inboxEffectPreview = null;

    this.calendarRows = null;
    this.calendarSources = [];
    this.calendarFreshness = null;
    this.calendarConflicts = [];
    this.enabledCalendarSources = null;
    this.calHideMirrors = true;
    this.calIncludeHidden = false;
    this.calViewMode = "day";
    this.calDate = todayIsoDate();
    this.calPage = 1;
    this.calPageSize = 50;

    this.planningCapacity = null;
    this.planPage = 1;
    this.planPageSize = 15;
    this.todayTaskFilter = "active";
    this.todayTaskPage = 1;
    this.todayTaskPageSize = 20;
    this.projectTaskFilter = "all";
    this.projectTaskQuery = "";
    this.tasksPage = 1;
    this.tasksPageSize = 50;
    this.showAllProjectChips = false;
    this.invPage = 1;
    this.knowPage = 1;
    this.workforcePage = 1;
    this.actPage = 1;
    this.focusItems = [];
    this.pinnedIds = new Set();

    this.editingTaskId = null;
    this.creatingTask = false;
    this.creatingProject = false;
    this.projectDraft = { title: "", state: "active" };
    this.creatingKnowledge = false;
    this.knowledgeDraft = { title: "", body: "" };
    this.knowledgeQuery = "";
    this.knowledgeResults = [];
    this.workspaceBindings = [];
    this.inventoryGlobal = null;
    this.inventoryHealth = null;
    this.inventoryProjectView = null;
    this.inventoryConflicts = [];

    this.machineList = [];
    this.selectedMachineId = null;
    this.machineHealth = null;
    this.machineDiagnose = null;
    this.machineLocalStatus = null;
    this.peerStatus = null;
    this.peerConflicts = [];

    this.recentChanges = [];
    this.historyTarget = null;
    this.recordHistory = [];
    this.undoPreview = null;
    this.outcomeLookupQuery = "";
    this.outcomeLookupResult = null;
    this.recentEffects = [];
    this.recentJobs = [];
    this.recentJobExceptions = [];

    this.settingsData = {};
    this.runtimeRootDraft = "";

    this.savingTask = false;
    this.busyAction = null;
    this.pendingMutationReqId = null;
    this.statusNotice = null;
    this.discussPreview = null;
    this.discussHandoff = null;
    this.pausedForHidden = false;
    this._fresh = false;
    this.reconnectDelayMs = 1500;
    this._nextReconnectAt = 0;

    const saved = loadDraftBackup();
    this.taskDraft = saved.taskDraft || { id: "", title: "", priority: 3, state: "open", due: "", blocker_note: "", blocked_by: [] };
    this.taskDraft.priority = normalizePriority(this.taskDraft.priority);
    if (!this.taskDraft.state) this.taskDraft.state = "open";
    if (!Array.isArray(this.taskDraft.blocked_by)) this.taskDraft.blocked_by = [];
    if (Array.isArray(saved.pinnedIds)) this.pinnedIds = new Set(saved.pinnedIds);

    this.client = new MavenClient({
      runtimeRoot: opts.runtimeRoot,
      helperBin: opts.helperBin,
      scope: "ui.read_write",
      onState: () => {
        if (!this.client.isConnected()) this._fresh = false;
        this._dirty = true;
      },
      onEvent: (ev) => {
        if (ev.kind === "gap") {
          this._needsSnapshot = true;
          this._forceNextRefresh = true;
          this._needsReload = true;
          this._dirty = true;
          return;
        }
        if (ev.kind === "changed") {
          const projs = Array.isArray(ev.projections) ? ev.projections : [];
          for (const p of projs) this._pendingProjections.add(p);
          const act = this.currentActivity();
          const snapshotViews = new Set(["today", "projects", "workforce"]);
          const touchesCore = projs.some(p => p === "projects" || p === "tasks" || p === "plan" || p === "workers");
          if (snapshotViews.has(act) && (touchesCore || projs.length === 0)) {
            this._needsSnapshot = true;
          } else if (act === "knowledge" && projs.includes("projects")) {
            this._needsSnapshot = true;
          } else {
            this._needsLightReload = true;
          }
          this._dirty = true;
        }
      },
    });
    this.runtimeRootDraft = this.client.runtimeRoot;
    this._bindTaskInputs();
    this._bindAuxiliaryInputs();

    if (checking()) return;

    // Listen to palette / key commands for this mod.
    cx.spawn(async (innerCx) => {
      for (;;) {
        const cmd = await nextCommand();
        if (cmd === "focus") {
          this.handle.focus();
        } else if (cmd === "refresh") {
          this.refreshSnapshot(innerCx);
        } else if (cmd === "reconnect") {
          this.reconnectNow(innerCx);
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
    for (const inp of [
      this.taskTitleInput,
      this.taskDueInput,
      this.taskBlockerInput,
      this.inboxFolderInput,
      this.projectTitleInput,
      this.projectTaskQueryInput,
      this.knowledgeQueryInput,
      this.knowledgeTitleInput,
      this.knowledgeBodyInput,
      this.outcomeLookupInput,
      this.runtimeRootInput,
      this.access?.input,
    ]) {
      if (inp) {
        try { inp.release(); } catch {}
      }
    }
    if (this.client) {
      await this.client.close();
    }
  }

  _bindTaskInputs() {
    for (const old of [this.taskTitleInput, this.taskDueInput, this.taskBlockerInput]) {
      if (old) { try { old.release(); } catch {} }
    }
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

  _bindAuxiliaryInputs() {
    this.inboxFolderInput = InputState.new({ value: String(this.inboxMoveFolder || "") });
    this.inboxFolderInput.on("change", (_e, innerCx) => {
      this.inboxMoveFolder = this.inboxFolderInput.value();
      innerCx.notify();
    });
    this.projectTitleInput = InputState.new({ value: String(this.projectDraft.title || "") });
    this.projectTitleInput.on("change", (_e, innerCx) => {
      this.projectDraft.title = this.projectTitleInput.value();
      innerCx.notify();
    });
    this.projectTaskQueryInput = InputState.new({ value: String(this.projectTaskQuery || "") });
    this.projectTaskQueryInput.on("change", (_e, innerCx) => {
      this.projectTaskQuery = this.projectTaskQueryInput.value();
      this.tasksPage = 1;
      innerCx.notify();
    });
    this.knowledgeQueryInput = InputState.new({ value: String(this.knowledgeQuery || "") });
    this.knowledgeQueryInput.on("change", (_e, innerCx) => {
      this.knowledgeQuery = this.knowledgeQueryInput.value();
      innerCx.notify();
    });
    this.knowledgeTitleInput = InputState.new({ value: String(this.knowledgeDraft.title || "") });
    this.knowledgeTitleInput.on("change", (_e, innerCx) => {
      this.knowledgeDraft.title = this.knowledgeTitleInput.value();
      innerCx.notify();
    });
    this.knowledgeBodyInput = InputState.new({ value: String(this.knowledgeDraft.body || "") });
    this.knowledgeBodyInput.on("change", (_e, innerCx) => {
      this.knowledgeDraft.body = this.knowledgeBodyInput.value();
      innerCx.notify();
    });
    this.outcomeLookupInput = InputState.new({ value: String(this.outcomeLookupQuery || "") });
    this.outcomeLookupInput.on("change", (_e, innerCx) => {
      this.outcomeLookupQuery = this.outcomeLookupInput.value();
      innerCx.notify();
    });
    this.runtimeRootInput = InputState.new({ value: String(this.runtimeRootDraft || "") });
    this.runtimeRootInput.on("change", (_e, innerCx) => {
      this.runtimeRootDraft = this.runtimeRootInput.value();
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
    if (canShowWorkspace()) run("layout.show", { id: "nexus-workspace" });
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

  reconnectNow(cx) {
    this.reconnectDelayMs = 1500;
    this._nextReconnectAt = 0;
    this.busyAction = "Reconnecting…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      const activity = this.currentActivity();
      const act = ACTIVITIES.find(a => a.id === activity) || ACTIVITIES[0];
      await this.client.forceReconnect(act.projections);
      if (this.client.isConnected()) {
        this._subscribed = activity;
        await this._loadInitial(innerCx);
      }
      this.busyAction = null;
      innerCx.notify();
    });
  }

  _startSession(cx) {
    if (this.client.status === "connecting") return;
    this._nextReconnectAt = Date.now() + this.reconnectDelayMs;
    this.reconnectDelayMs = Math.min(this.reconnectDelayMs * 2, 15000);
    cx.spawn(async (innerCx) => {
      const activity = this.currentActivity();
      const act = ACTIVITIES.find(a => a.id === activity) || ACTIVITIES[0];
      await this.client.connect(act.projections);
      if (this.client.isConnected()) {
        this.reconnectDelayMs = 1500;
        this._nextReconnectAt = 0;
        this._subscribed = activity;
        await this._loadInitial(innerCx);
      }
      innerCx.notify();
    });
  }

  async _loadPersistedUiPreferences() {
    try {
      const st = await this.client.request("ui.state.get", { view_id: "nexus" });
      const filters = st?.filters || {};
      if ([25, 50, 100].includes(filters.inboxPageSize)) this.inboxPageSize = filters.inboxPageSize;
      if ([25, 50, 100].includes(filters.tasksPageSize)) this.tasksPageSize = filters.tasksPageSize;
      if (typeof filters.calHideMirrors === "boolean") this.calHideMirrors = filters.calHideMirrors;
      if (typeof filters.calIncludeHidden === "boolean") this.calIncludeHidden = filters.calIncludeHidden;
      if (["all", "local", "remote"].includes(filters.machineFilter)) this.machineFilter = filters.machineFilter;
      if (Array.isArray(st?.pinned_ids) && st.pinned_ids.length && this.pinnedIds.size === 0) {
        this.pinnedIds = new Set(st.pinned_ids);
      }
    } catch {}
  }

  async _loadActivityData(activity) {
    if (activity === "knowledge") {
      await this._fetchKnowledgeAndInventory();
    } else if (activity === "machines") {
      await this._fetchMachinesAndTransport();
    } else if (activity === "activity") {
      await this._fetchActivityData();
    } else if (activity === "settings") {
      await this._fetchSettingsData();
    } else if (activity === "inbox" && Array.isArray(this.snapshot?.health?.extensions) && this.snapshot.health.extensions.includes("inbox")) {
      try {
        const rr = await this.client.request("inbox.rule_list", {});
        this.inboxRules = Array.isArray(rr?.items) ? rr.items : (Array.isArray(rr?.rules) ? rr.rules : []);
      } catch {}
    }
  }

  async _loadInitial(cx, { mode = "snapshot" } = {}) {
    if (this._refreshInFlight) return;
    const session = this.client.sessionId;
    const activity = this.currentActivity();
    this._refreshInFlight = true;
    this.busyAction = mode === "snapshot" ? "Syncing snapshot…" : `Refreshing ${activity}…`;
    try {
      if (mode === "snapshot" || !this.snapshot) {
        const visible = visibleForActivity(activity);
        const snap = await this.client.request("view.snapshot", { visible });
        if (session !== this.client.sessionId) return;
        const prev = this.snapshot || {};
        this.snapshot = {
          ...prev,
          ...snap,
          inbox: visible.includes("inbox") ? snap.inbox : (prev.inbox || snap.inbox || []),
          calendar: visible.includes("calendar") ? snap.calendar : (prev.calendar || snap.calendar || []),
          plan: visible.includes("plan") ? snap.plan : (prev.plan || snap.plan || []),
        };
        for (const v of visible) this._loadedVisible.add(v);
        this.snapshotCount += 1;
        this.lastSnapshotBytes = this.client.lastFrameBytes || 0;
        this._lastSnapshotAt = Date.now();
        this._fresh = true;
        if (typeof snap?.sequence === "number") this.client.sequence = Math.max(this.client.sequence, snap.sequence);
        this.statusNotice = null;
        if (!this._prefsLoaded) {
          this._prefsLoaded = true;
          await this._loadPersistedUiPreferences();
        }
        try {
          const focusRes = await this.client.request("focus.list", {});
          this.focusItems = Array.isArray(focusRes?.items) ? focusRes.items : [];
        } catch {}
        try {
          this.peerStatus = await this.client.request("peer.status", {});
        } catch {}
        const exts = Array.isArray(snap?.health?.extensions) ? snap.health.extensions : [];
        if (exts.includes("calendar") && (activity === "today" || activity === "calendar")) {
          await this._fetchCalendarData();
        }
        if (exts.includes("planning") && activity === "today") {
          try {
            this.planningCapacity = await this.client.request("planning.capacity", {});
          } catch {}
        }
        await this._loadActivityData(activity);
        if (this.pendingMutationReqId) {
          const outcome = await this.client.recoverOutcome(this.pendingMutationReqId);
          if (outcome?.found) {
            this.statusNotice = `Recovered outcome for ${this.pendingMutationReqId} (ok=${outcome.ok})`;
            this.pendingMutationReqId = null;
          }
        }
      } else {
        // Lightweight view-scoped refresh: never re-serializes multi-MB view.snapshot.
        this._lastLightRefreshAt = Date.now();
        if (activity === "calendar") {
          await this._fetchCalendarData();
        } else if (activity === "health") {
          try {
            const st = await this.client.request("system.status", {});
            if (this.snapshot) this.snapshot = { ...this.snapshot, health: { ...(this.snapshot.health || {}), ...st } };
          } catch {}
          try { this.peerStatus = await this.client.request("peer.status", {}); } catch {}
        } else {
          await this._loadActivityData(activity);
        }
        this._fresh = true;
      }
    } catch (err) {
      if (session !== this.client.sessionId) return;
      this._fresh = false;
      this.statusNotice = `Snapshot error: ${String(err?.message ?? err)}`;
    } finally {
      this._refreshInFlight = false;
      this.busyAction = null;
    }
    cx.notify();
  }

  _tick(cx) {
    this.client.expirePending();
    if (this._dirty) {
      this._dirty = false;
      cx.notify();
    }
    if (window()?.visible === false) {
      this.pausedForHidden = true;
      this._fresh = false;
      return;
    }
    if (this.pausedForHidden) {
      this.pausedForHidden = false;
      this._nextReconnectAt = 0;
      this._needsSnapshot = true;
      this._forceNextRefresh = true;
      this._needsReload = true;
    }
    if (!this.client.isConnected()) {
      if (!(this._nextReconnectAt > Date.now())) this._startSession(cx);
      return;
    }
    if (this._refreshInFlight) return;

    const activity = this.currentActivity();
    if (this._subscribed !== activity) {
      this._subscribed = activity;
      this._needsLightReload = false;
      const neededVisible = visibleForActivity(activity);
      const missingVisible = !this.snapshot || neededVisible.some(v => !this._loadedVisible.has(v));
      const mode = (missingVisible || this._needsSnapshot || this._needsReload) ? "snapshot" : "activity";
      this._needsSnapshot = false;
      this._needsReload = false;
      this._forceNextRefresh = false;
      cx.spawn(async (innerCx) => {
        try {
          const act = ACTIVITIES.find(a => a.id === activity) || ACTIVITIES[0];
          await this.client.subscribe(act.projections);
          if (activity === this.currentActivity()) await this._loadInitial(innerCx, { mode });
        } catch (err) {
          this._subscribed = null;
          this.statusNotice = `Subscription error: ${String(err?.message ?? err)}`;
          innerCx.notify();
        }
      });
      return;
    }

    const now = Date.now();
    if (this._needsSnapshot || this._needsReload) {
      if (this._forceNextRefresh || (now - this._lastSnapshotAt) >= this.minSnapshotIntervalMs) {
        this._needsSnapshot = false;
        this._needsReload = false;
        this._needsLightReload = false;
        this._forceNextRefresh = false;
        this._pendingProjections.clear();
        cx.spawn(async (innerCx) => {
          await this._loadInitial(innerCx, { mode: "snapshot" });
        });
      }
      return;
    }

    if (this._needsLightReload && (now - this._lastLightRefreshAt) >= this.minLightRefreshIntervalMs) {
      this._needsLightReload = false;
      this._pendingProjections.clear();
      cx.spawn(async (innerCx) => {
        await this._loadInitial(innerCx, { mode: "activity" });
      });
    }
  }

  refreshSnapshot(cx) {
    if (!this.client.isConnected()) {
      this.reconnectNow(cx);
      return;
    }
    this._needsSnapshot = false;
    this._needsReload = false;
    this._forceNextRefresh = false;
    cx.spawn(async (innerCx) => {
      await this._loadInitial(innerCx, { mode: "snapshot" });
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
    this.tasksPage = 1;
    this.creatingTask = false;
    cx.notify();
  }

  clearProjectTaskQuery(cx) {
    this.projectTaskQuery = "";
    this.tasksPage = 1;
    if (this.projectTaskQueryInput) { try { this.projectTaskQueryInput.release(); } catch {} }
    this.projectTaskQueryInput = InputState.new({ value: "" });
    this.projectTaskQueryInput.on("change", (_e, innerCx) => {
      this.projectTaskQuery = this.projectTaskQueryInput.value();
      this.tasksPage = 1;
      innerCx.notify();
    });
    cx.notify();
  }

  openCompanionFor(pid, cx) {
    setShared("maven.companion.selected_project", pid);
    run("layout.show", { id: "companion" });
    cx.notify();
  }

  // --- Projects & Tasks workflows ---

  toggleNewProject(cx) {
    this.creatingProject = !this.creatingProject;
    if (this.creatingProject) {
      this.projectDraft = { title: "", state: "active" };
      if (this.projectTitleInput) { try { this.projectTitleInput.release(); } catch {} }
      this.projectTitleInput = InputState.new({ value: "" });
      this.projectTitleInput.on("change", (_e, innerCx) => {
        this.projectDraft.title = this.projectTitleInput.value();
        innerCx.notify();
      });
    }
    cx.notify();
  }

  createProject(cx) {
    const title = String(this.projectDraft?.title || "").trim();
    if (!this.client.isConnected() || !title) return;
    const pid = makeUuidV4();
    const reqId = makeRequestId("proj");
    this.busyAction = "Creating project…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("project.save", {
          project_id: pid,
          id: pid,
          data: { title, state: this.projectDraft.state || "active" },
          expected: null,
          request_id: reqId,
        });
        this.creatingProject = false;
        this.selectedProjectId = pid;
        this.statusNotice = `Created project ${title}`;
        await this._loadInitial(innerCx);
      } catch (err) {
        this.statusNotice = `Project create rejected: ${String(err?.message ?? err)}`;
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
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

  quickTaskState(rec, nextState, cx) {
    if (!this.client.isConnected() || this.savingTask) return;
    const reqId = makeRequestId("tstate");
    this.pendingMutationReqId = reqId;
    this.savingTask = true;
    this.busyAction = `Updating task ${rec.id}…`;
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("task.save", {
          project_id: rec.project_id,
          id: rec.id,
          data: { ...(rec.data || {}), state: nextState },
          expected: rec.revision ?? null,
          request_id: reqId,
        });
        this.pendingMutationReqId = null;
        this.statusNotice = `Updated task ${rec.id} → ${nextState.replace(/_/g, " ")}`;
        await this._loadInitial(innerCx);
      } catch (err) {
        this.statusNotice = `Update rejected: ${String(err?.message ?? err)}`;
      } finally {
        this.savingTask = false;
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  reopenTask(rec, cx) {
    this.quickTaskState(rec, "open", cx);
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

  // --- Inbox workflows ---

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

  moveInboxToFolder(cx) {
    const folder = String(this.inboxMoveFolder || "").trim();
    if (!folder) return;
    this.applyInboxDecision({ action: "move", folder }, cx);
  }

  openFrozenInbox(cx) {
    if (!this.client.isConnected()) return;
    const args = { page: this.inboxPage, page_size: this.inboxPageSize };
    if (this.inboxReview?.review_id) args.review_id = this.inboxReview.review_id;
    this.busyAction = "Opening frozen inbox…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        this.inboxReview = await this.client.request("inbox.open", args);
        this.inboxPage = this.inboxReview?.pagination?.page ?? this.inboxPage;
        this.statusNotice = `Frozen inbox ${this.inboxReview.review_id} (${(this.inboxReview.rows || this.inboxReview.items || []).length} rows on page ${this.inboxPage})`;
      } catch (err) {
        this.statusNotice = `Inbox open rejected: ${String(err?.message ?? err)}`;
      } finally {
        this.busyAction = null;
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
    this.busyAction = "Staging inbox decision…";
    cx.notify();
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
      } finally {
        this.busyAction = null;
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

  // --- Calendar workflows ---

  async _fetchCalendarData() {
    try {
      const srcRes = await this.client.request("calendar.source.list", {});
      this.calendarSources = Array.isArray(srcRes?.sources) ? srcRes.sources : (Array.isArray(srcRes?.items) ? srcRes.items : []);
    } catch {}
    try {
      const args = {
        date: this.calDate,
        view: this.calViewMode,
        hide_mirrors: this.calHideMirrors,
        include_hidden: this.calIncludeHidden,
      };
      if (this.enabledCalendarSources) args.source_ids = [...this.enabledCalendarSources];
      const calRes = await this.client.request("calendar.list", args);
      this.calendarRows = Array.isArray(calRes?.rows) ? calRes.rows : (Array.isArray(calRes?.events) ? calRes.events : []);
      if (!this.calendarSources.length && Array.isArray(calRes?.calendars)) {
        this.calendarSources = calRes.calendars;
      }
    } catch {}
    try {
      this.calendarFreshness = await this.client.request("calendar.freshness", {});
    } catch {}
    try {
      const cf = await this.client.request("calendar.conflicts", { date: this.calDate, view: this.calViewMode });
      this.calendarConflicts = Array.isArray(cf?.conflicts) ? cf.conflicts : (Array.isArray(cf?.items) ? cf.items : []);
    } catch {}
  }

  loadCalendarView(cx) {
    if (!this.client.isConnected()) return;
    this.busyAction = "Loading calendar…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this._fetchCalendarData();
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  setCalendarMode(mode, cx) {
    this.calViewMode = mode === "week" ? "week" : "day";
    this.loadCalendarView(cx);
  }

  shiftCalendarDate(step, cx) {
    const delta = this.calViewMode === "week" ? step * 7 : step;
    this.calDate = shiftIsoDate(this.calDate, delta);
    this.loadCalendarView(cx);
  }

  resetCalendarDate(cx) {
    this.calDate = todayIsoDate();
    this.loadCalendarView(cx);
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

  // --- Knowledge & Inventory workflows ---

  async _fetchKnowledgeAndInventory() {
    try {
      this.inventoryGlobal = await this.client.request("inventory.global.view", {});
    } catch {}
    try {
      this.inventoryHealth = await this.client.request("inventory.health", {});
    } catch {}
    try {
      const cf = await this.client.request("inventory.conflict.list", { status: "unresolved" });
      this.inventoryConflicts = Array.isArray(cf?.conflicts) ? cf.conflicts : [];
    } catch {}
    try {
      const wsRes = await this.client.request("workspace.list", {});
      this.workspaceBindings = Array.isArray(wsRes?.items) ? wsRes.items : [];
    } catch {}
    if (this.selectedProjectId) {
      try {
        this.inventoryProjectView = await this.client.request("inventory.project.view", { project_id: this.selectedProjectId });
      } catch {}
    }
    try {
      if (String(this.knowledgeQuery || "").trim()) {
        const sr = await this.client.request("knowledge.search", {
          query: this.knowledgeQuery.trim(),
          project_id: this.selectedProjectId,
        });
        this.knowledgeResults = Array.isArray(sr?.items) ? sr.items : [];
      } else {
        const kr = await this.client.request("knowledge.list", this.selectedProjectId ? { project_id: this.selectedProjectId } : {});
        this.knowledgeResults = Array.isArray(kr?.items) ? kr.items : [];
      }
    } catch {}
  }

  loadKnowledgeAndInventory(cx) {
    if (!this.client.isConnected()) return;
    this.busyAction = "Loading knowledge & inventory…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this._fetchKnowledgeAndInventory();
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  inspectProjectInventory(pid, cx) {
    this.selectedProjectId = pid;
    this.loadKnowledgeAndInventory(cx);
  }

  runKnowledgeSearch(cx) {
    this.loadKnowledgeAndInventory(cx);
  }

  clearKnowledgeSearch(cx) {
    this.knowledgeQuery = "";
    if (this.knowledgeQueryInput) { try { this.knowledgeQueryInput.release(); } catch {} }
    this.knowledgeQueryInput = InputState.new({ value: "" });
    this.knowledgeQueryInput.on("change", (_e, innerCx) => {
      this.knowledgeQuery = this.knowledgeQueryInput.value();
      innerCx.notify();
    });
    this.loadKnowledgeAndInventory(cx);
  }

  toggleNewKnowledge(cx) {
    this.creatingKnowledge = !this.creatingKnowledge;
    if (this.creatingKnowledge) {
      this.knowledgeDraft = { title: "", body: "" };
      if (this.knowledgeTitleInput) { try { this.knowledgeTitleInput.release(); } catch {} }
      if (this.knowledgeBodyInput) { try { this.knowledgeBodyInput.release(); } catch {} }
      this.knowledgeTitleInput = InputState.new({ value: "" });
      this.knowledgeTitleInput.on("change", (_e, innerCx) => {
        this.knowledgeDraft.title = this.knowledgeTitleInput.value();
        innerCx.notify();
      });
      this.knowledgeBodyInput = InputState.new({ value: "" });
      this.knowledgeBodyInput.on("change", (_e, innerCx) => {
        this.knowledgeDraft.body = this.knowledgeBodyInput.value();
        innerCx.notify();
      });
    }
    cx.notify();
  }

  saveKnowledgeProposal(cx) {
    const title = String(this.knowledgeDraft?.title || "").trim();
    const body = String(this.knowledgeDraft?.body || "").trim();
    if (!this.client.isConnected() || !this.selectedProjectId || !title || !body) return;
    const reqId = makeRequestId("know");
    this.busyAction = "Saving knowledge proposal…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("knowledge.save", {
          project_id: this.selectedProjectId,
          id: `know-${Date.now().toString(36)}`,
          data: { title, body, status: "proposed" },
          expected: null,
          request_id: reqId,
        });
        this.creatingKnowledge = false;
        this.statusNotice = `Saved proposed knowledge: ${title}`;
        await this._fetchKnowledgeAndInventory();
      } catch (err) {
        this.statusNotice = `Knowledge save rejected: ${String(err?.message ?? err)}`;
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  // --- Machines & Transport Health workflows ---

  async _fetchMachinesAndTransport() {
    try {
      const ml = await this.client.request("machine.list", {});
      this.machineList = Array.isArray(ml?.items) ? ml.items : [];
    } catch {}
    try {
      this.machineLocalStatus = await this.client.request("machine.status", {});
    } catch {}
    try {
      this.peerStatus = await this.client.request("peer.status", {});
    } catch {}
    try {
      const pc = await this.client.request("peer.conflicts", {});
      this.peerConflicts = Array.isArray(pc?.items) ? pc.items : [];
    } catch {}
    try {
      this.inventoryHealth = await this.client.request("inventory.health", {});
    } catch {}
    const targetId = this.selectedMachineId
      || this.machineList.find(m => m.local)?.device_id
      || this.machineLocalStatus?.device_id
      || null;
    if (targetId) {
      this.selectedMachineId = targetId;
      try {
        this.machineHealth = await this.client.request("machine.health", { device_id: targetId });
      } catch {}
    }
  }

  loadMachinesAndTransport(cx) {
    if (!this.client.isConnected()) return;
    this.busyAction = "Loading machines & transport…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this._fetchMachinesAndTransport();
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  inspectMachine(deviceId, cx) {
    if (!this.client.isConnected() || !deviceId) return;
    this.selectedMachineId = deviceId;
    this.machineDiagnose = null;
    this.busyAction = `Inspecting ${deviceId.slice(0, 10)}…`;
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        this.machineHealth = await this.client.request("machine.health", { device_id: deviceId });
      } catch (err) {
        this.statusNotice = `Machine health failed: ${String(err?.message ?? err)}`;
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  diagnoseMachine(deviceId, cx) {
    if (!this.client.isConnected() || !deviceId) return;
    this.busyAction = "Running read-only diagnostics…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        this.machineDiagnose = await this.client.request("machine.diagnose", { device_id: deviceId });
      } catch (err) {
        this.statusNotice = `Machine diagnose failed: ${String(err?.message ?? err)}`;
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  // --- Activity & Undo workflows ---

  async _fetchActivityData() {
    try {
      const seq = Math.max(0, (this.client.sequence || 0) - 50);
      const ch = await this.client.request("changes.read", { sequence: seq, wait: 0 });
      const items = Array.isArray(ch?.items) ? ch.items : [];
      this.recentChanges = [...items].reverse();
    } catch {}
    try {
      const fx = await this.client.request("effect.list", {});
      this.recentEffects = Array.isArray(fx?.items) ? fx.items : (Array.isArray(fx?.effects) ? fx.effects : []);
    } catch {}
    try {
      const jb = await this.client.request("job.list", {});
      this.recentJobs = Array.isArray(jb?.items) ? jb.items : (Array.isArray(jb?.jobs) ? jb.jobs : []);
    } catch {}
    try {
      const je = await this.client.request("job.exceptions", {});
      this.recentJobExceptions = Array.isArray(je?.items) ? je.items : (Array.isArray(je?.exceptions) ? je.exceptions : []);
    } catch {}
  }

  loadActivityView(cx) {
    if (!this.client.isConnected()) return;
    this.busyAction = "Loading activity log…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this._fetchActivityData();
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  inspectRecordHistory(projectId, kind, id, cx) {
    if (!this.client.isConnected() || !kind || !id) return;
    const op = `${kind}.history`;
    this.historyTarget = { project_id: projectId, kind, id };
    this.undoPreview = null;
    setShared("maven.nexus.activity", "activity");
    this.busyAction = `Loading ${kind} history…`;
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        const res = await this.client.request(op, { project_id: projectId, id });
        this.recordHistory = Array.isArray(res?.items) ? res.items : [];
      } catch (err) {
        this.recordHistory = [];
        this.statusNotice = `History load failed: ${String(err?.message ?? err)}`;
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  previewUndo(target, beforeRev, afterRev, cx) {
    if (!this.client.isConnected() || !target || !beforeRev || !afterRev) return;
    this.busyAction = "Previewing undo…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        // Request server-side field-level undo preview (NEVER passes 'preview' token).
        this.undoPreview = await this.client.request("activity.undo", {
          project_id: target.project_id,
          kind: target.kind,
          id: target.id,
          before: beforeRev.revision,
          after: afterRev.revision,
        });
      } catch {
        // Fallback to exact local read-only field diff if runtime UI channel hasn't enabled activity.undo preview yet.
        const currentRev = this.recordHistory[this.recordHistory.length - 1] || afterRev;
        this.undoPreview = computeLocalUndoDiff(target, beforeRev, afterRev, currentRev);
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  lookupOperationId(cx) {
    const reqId = String(this.outcomeLookupQuery || "").trim();
    if (!this.client.isConnected() || !reqId) return;
    cx.spawn(async (innerCx) => {
      try {
        this.outcomeLookupResult = await this.client.request("operation.lookup", { request_id: reqId });
      } catch (err) {
        this.outcomeLookupResult = { status: "error", message: String(err?.message ?? err) };
      }
      innerCx.notify();
    });
  }

  // --- Settings workflows ---

  _showAccess(policy, notice = "") {
    this.access?.input.release();
    this.access = {
      session: this.client.sessionId, policy, mode: policy.mode, notice,
      input: InputState.new({ value: policy.vaults.join(", ") }),
    };
  }

  saveAccess(cx) {
    const access = this.access;
    if (!this.client.isConnected() || access?.session !== this.client.sessionId ||
        access.saving || access.mode === "unconfigured") return;
    const mode = access.mode;
    const vaults = mode === "restricted" ? [...new Set(access.input.value().split(/[,\s]+/).filter(Boolean))] : [];
    if (mode === "restricted" && (!vaults.length || vaults.some(id => !/^[a-z2-7]{26}$/.test(id)))) {
      access.notice = "Enter at least one 26-character vault ID using only a–z and 2–7.";
      cx.notify();
      return;
    }
    access.saving = true;
    access.notice = "Saving…";
    cx.notify();
    cx.spawn(async innerCx => {
      try {
        if (access.session !== this.client.sessionId) return;
        const policy = await this.client.request("secret.access.set", {
          mode, vaults, expected: access.policy, request_id: makeRequestId("access"),
        });
        if (access === this.access) this._showAccess(policy, "Saved on this device.");
      } catch (err) {
        access.notice = err?.message?.startsWith("1Password access changed")
          ? "Access changed elsewhere. Nothing saved. Refresh Settings to see the new choice."
          : "Could not confirm the change. Refresh to check current access.";
      } finally {
        access.saving = false;
        innerCx.notify();
      }
    });
  }

  async _fetchSettingsData(refreshAccess = false) {
    const data = {};
    try {
      const sk = await this.client.request("skill.list", {});
      data.skills = Array.isArray(sk?.items) ? sk.items : (Array.isArray(sk?.skills) ? sk.skills : []);
    } catch {}
    try {
      const rl = await this.client.request("rule.list", {});
      data.rules = Array.isArray(rl?.items) ? rl.items : (Array.isArray(rl?.rules) ? rl.rules : []);
    } catch {}
    try {
      const vs = await this.client.request("vault.source_list", {});
      data.vaultSources = Array.isArray(vs?.sources) ? vs.sources : (Array.isArray(vs?.items) ? vs.items : []);
    } catch {}
    try { data.collectStatus = await this.client.request("collect.status", {}); } catch {}
    try { data.recoveryAuthority = await this.client.request("recovery.authority.status", {}); } catch {}
    try { data.secretStoreStatus = await this.client.request("secret.os_store.status", {}); } catch {}
    try { data.localBindingReadiness = await this.client.request("local_binding.readiness", {}); } catch {}
    try { data.mailAdapterReadiness = await this.client.request("mail_adapter.readiness", {}); } catch {}
    try { data.templatesInfo = await this.client.request("ui.templates.info", { kind: "all" }); } catch {}
    const previous = this.access;
    const session = this.client.sessionId;
    // A clean view follows CLI changes. Only explicit Refresh discards a draft.
    const sameSession = previous && previous.session === session;
    const mode = previous?.mode;
    const text = previous?.input.value();
    const clean = sameSession && mode === previous.policy.mode && text === previous.policy.vaults.join(", ");
    if (!sameSession || (!previous.saving && (refreshAccess || clean))) {
      let policy;
      try { policy = await this.client.request("secret.access.get", {}); } catch {}
      if (session === this.client.sessionId && previous === this.access &&
          (!sameSession || (!previous.saving && previous.mode === mode && previous.input.value() === text))) {
        if (policy) this._showAccess(policy);
        else {
          previous?.input.release();
          this.access = null;
        }
      }
    }
    this.settingsData = data;
  }

  loadSettingsView(cx) {
    if (!this.client.isConnected()) return;
    this.busyAction = "Loading settings…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this._fetchSettingsData(true);
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  pingRuntime(cx) {
    if (!this.client.isConnected()) return;
    cx.spawn(async (innerCx) => {
      try {
        await this.client.ping();
        this.statusNotice = `Runtime ping OK (${this.client.lastLatencyMs ?? 0}ms, seq ${this.client.sequence})`;
      } catch (err) {
        this.statusNotice = `Ping failed: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  applyRuntimeRoot(cx) {
    const next = String(this.runtimeRootDraft || "").trim();
    if (!next.startsWith("/")) {
      this.statusNotice = "Data directory must be an absolute path starting with /";
      cx.notify();
      return;
    }
    this.client.runtimeRoot = next;
    if (!checking()) {
      try { localStorage.setItem("maven.root", next); } catch {}
    }
    this.statusNotice = `Using MAVEN data directory ${next}`;
    this.reconnectNow(cx);
  }

  updateUiPreference(key, value, cx) {
    if (key === "inboxPageSize") this.inboxPageSize = value;
    if (key === "tasksPageSize") { this.tasksPageSize = value; this.tasksPage = 1; }
    if (key === "calHideMirrors") this.calHideMirrors = Boolean(value);
    if (key === "calIncludeHidden") this.calIncludeHidden = Boolean(value);
    if (key === "machineFilter") this.machineFilter = value;
    if (this.client.isConnected()) {
      cx.spawn(async (innerCx) => {
        try {
          await this.client.request("ui.state.save", {
            view_id: "nexus",
            filters: {
              inboxPageSize: this.inboxPageSize,
              tasksPageSize: this.tasksPageSize,
              calHideMirrors: this.calHideMirrors,
              calIncludeHidden: this.calIncludeHidden,
              machineFilter: this.machineFilter,
            },
          });
          this.statusNotice = `Saved UI preference: ${key}`;
        } catch (err) {
          this.statusNotice = `Preference save failed: ${String(err?.message ?? err)}`;
        }
        innerCx.notify();
      });
    }
    cx.notify();
  }

  // --- Task editor & Discuss ---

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
    this.busyAction = "Saving task…";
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
      } finally {
        this.savingTask = false;
        this.busyAction = null;
      }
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

  // --- Chrome & Layout Parts ---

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
    const byMachine = new Map([[null, []]]);
    const remoteSpaces = new Set();
    for (const space of spaces()) {
      if (!byMachine.has(space.machine)) byMachine.set(space.machine, []);
      byMachine.get(space.machine).push(space);
      if (space.machine) remoteSpaces.add(space.id);
    }
    const allAgents = agents();
    const filteredAgents = allAgents.filter(a => {
      const isRemote = remoteSpaces.has(a.space);
      if (this.machineFilter === "local") return !isRemote;
      if (this.machineFilter === "remote") return isRemote;
      return true;
    });

    const mainActs = ACTIVITIES.slice(0, 6);
    const sysActs = ACTIVITIES.slice(6);

    return v_flex().id("nx-nav").size_full().min_h(0).px(narrow ? 4 : 8).py(6).gap(6)
      .overflow_y_scrollbar().mode("hover").track_scroll(this.scroll)
      .when(canShowWorkspace(), el => el.child(
        pillButton(t, "nx-show-workspace", narrow ? "»" : "Show Nexus",
          () => run("layout.show", { id: "nexus-workspace" }), { hint: "Show Nexus workspace" })
      ))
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
      .when(!narrow, el => el.child(div().mt(6).px(6).text_size(10.5).font_semibold().text_color(t.dim).child("SPACES")))
      .children(Array.from(byMachine, ([machine, group]) => {
        const label = machine || (window()?.platform === "macos" ? "This Mac" : "This computer");
        const foldKey = `maven.nexus.spaces.collapsed:${machine || ""}`;
        const collapsed = shared(foldKey) === true;
        return v_flex().flex_none().gap(3).border_t(1).border_color(t.border).pt(4)
          .child(h_flex().px(narrow ? 0 : 6).h(23).items_center().gap(6)
            .child(h_flex().id(`nx-fold-${machine || ""}`).flex_1().min_w(0).h(23).items_center()
              .gap(narrow ? 2 : 6).px(narrow ? 0 : 4).rounded(4).text_color(t.muted)
              .hover(s => s.bg(t.hover).text_color(t.foreground)).cursor_pointer()
              .tooltip(`${collapsed ? "Expand" : "Collapse"} ${label} (${group.length})`)
              .on_click(() => setShared(foldKey, !collapsed))
              .child(div().text_size(11).child(collapsed ? "▸" : "▾"))
              .child(div().flex_1().min_w(0).truncate().font_semibold().text_size(11.5)
                .child(narrow ? label.slice(0, 3) : label))
              .when(!narrow, el => el.child(div().text_size(10.5).text_color(t.dim).child(String(group.length)))))
            .when(!narrow, el => el.child(
              div().id(`nx-new-space-${machine || ""}`).px(6).rounded(4).text_size(14).text_color(t.muted)
                .hover(s => s.bg(t.hover).text_color(t.foreground)).cursor_pointer()
                .tooltip(`New space on ${label}`).on_click(() => run("space.new", { machine: machine || "" })).child("+"))))
          .children(collapsed ? [] : group.map(sp =>
            h_flex().id(`nx-space-${sp.id}`).h(26).px(narrow ? 0 : 8).gap(7).items_center()
              .when(narrow, el => el.justify_center())
              .rounded(6).when(sp.active, el => el.bg(t.raised))
              .text_color(sp.active ? t.foreground : t.muted)
              .hover(s => s.bg(t.hover).text_color(t.foreground)).cursor_pointer()
              .tooltip(`${sp.name} (${label})`)
              .on_click(() => run("space.select", { id: sp.id }))
              .child(div().text_size(11).text_color(sp.active ? t.accent : t.dim).child(machine ? "◇" : "●"))
              .when(!narrow, el => el.child(div().flex_1().min_w(0).truncate().text_size(12).child(sp.name)))
          ));
      }))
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
    const lOpts = layoutOptions() || {};
    const density = lOpts.density || "comfortable";
    const m = densityMetrics(density);
    const activity = this.currentActivity();
    const liveAgents = agents();
    const discussBanner = renderDiscussBanner(this, t, m);
    const inFlight = this.client.inFlight();
    const progressText = this.busyAction || (inFlight > 0 ? `${inFlight} request(s) in flight…` : null);
    const tProg = summarizeTransportProgress(this.peerStatus);
    const transportPill = !tProg
      ? null
      : tProg.integrityState === "failed"
        ? { status: "failed", label: "INTEGRITY FAILED" }
        : tProg.integrityState === "checking"
          ? { status: "connecting", label: `INTEGRITY ${tProg.integrityChecked}${tProg.integrityThrough ? `/${tProg.integrityThrough}` : ""}` }
          : tProg.failedRoutes > 0
            ? { status: "held", label: `ROUTE ERR (${tProg.failedRoutes})` }
            : tProg.remaining > 0
              ? { status: "connecting", label: `SYNC ${tProg.pct}% (${tProg.remaining} left)` }
              : null;
    const retryInSec = !this.client.isConnected() && this._nextReconnectAt > Date.now()
      ? Math.max(1, Math.ceil((this._nextReconnectAt - Date.now()) / 1000))
      : 0;

    let body;
    switch (activity) {
      case "inbox": body = renderInboxView(this, t, m); break;
      case "calendar": body = renderCalendarView(this, t, m); break;
      case "projects": body = renderProjectsView(this, t, m); break;
      case "knowledge": body = renderKnowledgeView(this, t, m); break;
      case "workforce": body = renderWorkforceView(this, t, m, liveAgents); break;
      case "machines": body = renderMachinesView(this, t, m); break;
      case "activity": body = renderActivityView(this, t, m); break;
      case "health": body = renderHealthView(this, t, m); break;
      case "settings": body = renderSettingsView(this, t, m, lOpts); break;
      default: body = renderTodayView(this, t, m); break;
    }

    return v_flex().id("nx-workspace").track_focus(this.handle)
      .on_size_change(({ width }, cx) => {
        const compact = width < 560;
        if (this.compactHeader !== compact) {
          this.compactHeader = compact;
          cx.notify();
        }
      })
      .on_key_down((e, cx) => {
        if (e.key === "r" && e.modifiers?.control) { this.refreshSnapshot(cx); cx.stop_propagation(); }
        if (e.key === "escape" && this.editingTaskId) { this.editingTaskId = null; cx.notify(); cx.stop_propagation(); }
      })
      .size_full().min_h(0).bg(t.background).text_color(t.foreground)
      .child(h_flex().h(40).flex_none().px(m.pad).gap(8).items_center().justify_between()
        .bg(t.chrome).border_b(1).border_color(t.border)
        .child(h_flex().flex_1().min_w(0).overflow_hidden().gap(8).items_center()
          .child(div().flex_none().text_size(12.5).font_semibold().text_color(t.accent).child(this.compactHeader ? "NEXUS" : "MAVEN // NEXUS"))
          .child(this.client.isConnected() && (!this._fresh || this._subscribed !== activity)
            ? statusBadge(t, "partial", "REFRESHING")
            : statusBadge(t, this.client.status))
          .when(Boolean(transportPill), el => el.child(
            statusBadge(t, transportPill.status, transportPill.label)
          ))
          .when(Boolean(progressText), el => el.child(
            div().px(7).py(2).rounded(5).bg(t.raised).text_size(11).text_color(t.working).child(`◐ ${progressText}`)
          ))
          .when(!this.client.isConnected() && retryInSec > 0, el => el.child(
            div().text_size(11).text_color(t.dim).child(`Retry in ${retryInSec}s`)
          )))
        .child(h_flex().flex_none().gap(6).items_center()
          .when(!this.client.isConnected(), el => el.child(
            pillButton(t, "nx-reconnect", "Reconnect", (_e, cx) => this.reconnectNow(cx), { primary: true })
          ))
          .when(this.client.isConnected() || !this.compactHeader, el => el.child(
            pillButton(t, "nx-refresh", this.compactHeader ? "↻" : "Refresh", (_e, cx) => this.refreshSnapshot(cx), { hint: "Refresh Nexus" })
          ))
          .child(pillButton(t, "nx-focus-term", this.compactHeader ? "←" : "Focus terminal", () => run("pane.go", { direction: "left" }), { hint: "Return focus to native terminal pane" }))
          .child(pillButton(t, "nx-hide-workspace", "Hide", () => run("layout.hide", { id: "nexus-workspace" }), { hint: "Hide Nexus · reopen from the sidebar" }))))
      .when(Boolean(this.statusNotice), el => el.child(
        h_flex().px(m.pad).py(5).bg(t.raised).border_b(1).border_color(t.border).justify_between().items_center()
          .child(div().text_size(11.5).text_color(t.foreground).child(this.statusNotice))
          .child(pillButton(t, "nx-notice-dismiss", "×", (_e, cx) => { this.statusNotice = null; cx.notify(); }))
      ))
      .child(v_flex().id("nx-ws-scroll").flex_1().min_h(0).p(m.pad).gap(m.gap + 2)
        .overflow_y_scrollbar().mode("hover").track_scroll(this.wsScrolls[activity] || this.wsScroll)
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
