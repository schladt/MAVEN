// MAVEN // NEXUS native Herdr mod (top bar, collapsible unified sidebar, footer,
// and activity-specific workspace). Preserves ordinary Herdr spaces & native terminals.
// Zero per-repaint exec; OS helper ui-ticket runs only on connect/reconnect.

import { View, div } from "gpui-kit";
import { h_flex, v_flex, InputState, ScrollHandle, Scrollbar } from "gpui-base";
import {
  agents,
  checking,
  focused,
  machines,
  layout,
  layoutOptions,
  nextCommand,
  panes,
  props,
  run,
  setShared,
  shared,
  spaces,
  theme,
  window,
} from "herdr";
import { MavenClient, makeRequestId } from "./protocol.js";
import { isCurrent, inboxTargets, loadDetail } from "./details.js";
import { renderVersionsView, loadVersions, refreshVersions } from "./versions.js";
import {
  ACTIVITIES,
  densityMetrics,
  normalizePriority,
  pillButton,
  renderActivityView,
  renderCalendarView,
  renderDiscussBanner,
  renderDetail,
  renderHealthView,
  renderInboxView,
  renderKnowledgeView,
  renderInventoryView,
  renderMachinesView,
  renderProjectsView,
  renderProjectPicker,
  renderSettingsView,
  renderTodayView,
  renderWorkforceView,
  statusBadge,
  summarizeTransportProgress,
  routeIssue,
  setTextScale,
  textSize,
} from "./views.js";

const DRAFT_STORAGE_KEY = "maven.nexus.drafts.v1";
const SNAPSHOT_COALESCE_MS = 5000;
const LIGHT_COALESCE_MS = 1500;

function visibleForActivity(activity) {
  if (activity === "today") return ["plan", "calendar"];
  if (activity === "calendar") return ["calendar"];
  return [];
}

const REVIEWER_MAX = 100;

function newInbox(sources = [], meta = null) {
  return { sources, meta, source: meta?.source, coverageOpen: false, page: 1, query: "", filter: "all",
    rows: [], checked: new Map(), loading: false, busy: false };
}

function findNode(node, id) {
  if (node?.id === id) return node;
  for (const child of node?.children ?? []) {
    const found = findNode(child, id);
    if (found) return found;
  }
  return null;
}

// Herdr keeps a hidden layout copy alive. Only that copy owns the socket and
// private state. A native tab is another viewport, never another login.
let workspace;

function tabPane(space, selectedOnly = false) {
  if (!space) return null;
  const tabs = space.tabs.filter(t => !selectedOnly || t.active);
  return panes().find(p => p.mod === "maven-nexus" && tabs.some(t => t.id === p.tab));
}

function canShowWorkspace() {
  return findNode(layout(), "nexus-workspace")?.hidden && !tabPane(spaces().find(s => s.active), true);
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
    const supplied = props() ?? {};
    const binding = findNode(layout(), "nexus-workspace")?.content?.props;
    this.part = supplied.part || "workspace";
    // Pane props can travel with a remote space. Never start a client from them.
    if (!checking() && this.part === "workspace" &&
        (workspace || !binding || supplied.part !== "workspace" || !binding.helperBin ||
         supplied.helperBin !== binding.helperBin || supplied.runtimeRoot !== binding.runtimeRoot ||
         supplied.projectId !== binding.projectId)) this.part = "tab";
    this.handle = cx.focus_handle();
    if (this.part === "tab") {
      // Restored panes may appear before the hidden layout block has initialized.
      if (!checking()) {
        if (!workspace && findNode(layout(), "nexus-workspace")?.hidden)
          run("layout.show", { id: "nexus-workspace" });
        this._commands(cx);
      }
      return;
    }
    const opts = binding ?? supplied;
    this.backStack = [];
    this.returns = new Map();
    this.scroll = ScrollHandle.new();
    this.wsScroll = ScrollHandle.new();
    this.detailScroll = null;
    this.detail = null;
    this.inbox = newInbox();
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

    this.fixedProject = opts.projectId ?? null;
    this.selectedProjectId = this.fixedProject;
    this.scopePinned = Boolean(this.fixedProject);
    this.scopeNote = this.fixedProject ? "Project only" : "Following terminal";
    this.spaceChoices = new Map();
    this.focusContext = null;
    this.picker = null;
    this.projectFilter = "";
    this.activities = this.fixedProject
      ? ACTIVITIES.filter(a => ["projects", "knowledge", "inventory", "activity", "today"].includes(a.id))
      : ACTIVITIES;
    this.showArchived = shared("maven.nexus.show_archived") === true;
    if (this.part !== "workspace") {
      if (!checking() && this.part === "nav") this._commands(cx);
      return;
    }
    workspace = this;
    this.archivedIds = new Set();
    this.selectedTasks = new Map();
    this.pinnedTasks = new Map();
    this.discussEpoch = 0;
    this.inboxPageSize = 50;
    this.inboxTargetProjectId = null;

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
    this.invPage = 1;
    this.knowPage = 1;
    this.workforcePage = 1;
    this.actPage = 1;
    this.focusItems = [];

    this.editingTaskId = null;
    this.creatingTask = false;
    this.creatingProject = false;
    this.projectDraft = { title: "", state: "active" };
    this.creatingKnowledge = false;
    this.knowledgeDraft = { title: "", body: "" };
    this.knowledgeQuery = "";
    this.projectView = null;
    this.inventoryHealth = null;

    this.machineList = [];
    this.selectedMachineId = null;
    this.machineHealth = null;
    this.machineDiagnose = null;
    this.machineLocalStatus = null;
    this.peerStatus = null;
    this.peerConflicts = null;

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
    this.reviewer = null;
    this.reviewerPollAt = 0;
    this.pausedForHidden = false;
    this._fresh = false;
    this.reconnectDelayMs = 1500;
    this._nextReconnectAt = 0;

    const saved = loadDraftBackup();
    this.drafts = new Map(Object.entries(saved.tasks || {}));
    if (saved.taskDraft?.project_id) this.drafts.set(saved.taskDraft.project_id, saved.taskDraft);
    this.notes = new Map(Object.entries(saved.notes || {}));
    if (this.notes.has(this.selectedProjectId)) {
      this.creatingKnowledge = true;
      this.knowledgeDraft = this.notes.get(this.selectedProjectId);
    }
    this.taskDraft = this.drafts.get(this.selectedProjectId) || this._newDraft();
    this.creatingTask = Boolean(this.taskDraft.creating);
    this.editingTaskId = this.taskDraft.editing ? this.taskDraft.id : null;

    this.client = new MavenClient({
      runtimeRoot: opts.runtimeRoot,
      helperBin: opts.helperBin,
      projectId: this.fixedProject,
      onState: () => {
        if (!this.client.isConnected()) {
          this._fresh = false;
          this.clearNavigation();
          this.machineList = [];
          this.inbox = newInbox();
          this.inboxTargetProjectId = null;
          this.discussEpoch++;
          this.discussPreview = this.discussHandoff = null;
        }
        this._dirty = true;
      },
      onEvent: (ev) => {
        if (ev.kind === "gap") {
          this.clearNavigation();
          this.discussPreview = this.discussHandoff = null;
          this.inbox = newInbox();
          this.inboxTargetProjectId = null;
          this.discussEpoch++;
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
          // Knowledge shares the projects projection, but isn't part of view.snapshot.
          const projectChanged = projs.includes("projects") &&
            (!ev.items?.length || ev.items.some(item => item.kind !== "knowledge"));
          const touchesCore = projs.some(p => p === "tasks" || p === "plan" || p === "workers");
          if (projectChanged || (snapshotViews.has(act) && (touchesCore || projs.length === 0))) {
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

    this._commands(cx);
    this._startSession(cx);
    cx.timer.every(500, inner => this._tick(inner));
    if (tabPane(spaces().find(s => s.active), true)) run("maven-nexus.repaint");
  }

  notifyViewport(cx) {
    cx.notify();
    // Host callbacks invalidate only their own copy. Wake the visible mod tab
    // for a completion owned by the hidden layout, without another timer.
    if (this.tabSpace && props()?.part !== "tab" && tabPane(spaces().find(s => s.active), true))
      run("maven-nexus.repaint");
  }

  _commands(cx) {
    cx.spawn(async inner => {
      for (;;) {
        const cmd = await nextCommand();
        if (cmd === "focus") { this.handle.focus(); continue; }
        if (this.part === "nav") {
          if (canShowWorkspace() && cmd.startsWith("activity-")) this.setActivity(cmd.slice(9), inner);
          continue;
        }
        const model = workspace;
        if (!model) continue;
        if (cmd === "dock" && this.part === "tab") model.dock(inner);
        else if (cmd === "refresh") model.refreshSnapshot(inner);
        else if (cmd === "reconnect") model.reconnectNow(inner);
        else if (cmd === "choose-project" && !model.fixedProject) model.togglePicker("scope", inner);
        else if (cmd.startsWith("activity-")) model.setActivity(cmd.slice(9), inner);
        // A repaint command must terminate here, not forward to another copy.
        inner.notify();
      }
    });
  }

  openTab(cx) {
    const space = spaces().find(s => s.active);
    const from = focused();
    if (!space || !from?.tab || from.space !== space.id) {
      this.statusNotice = "Select a terminal tab first.";
      cx.notify();
      return;
    }
    const existing = tabPane(space);
    if (existing?.tab === from.tab) return;
    this.returns.set(space.id, { tab: from.tab, pane: from.pane, terminal: from.terminal });
    if (existing) {
      run("tab.select", { id: existing.tab });
      run("pane.focus", { pane: existing.pane });
    } else run("tab.new", { name: "Nexus", space: space.id, mod: "maven-nexus", props: { part: "tab" } });
  }

  dock(cx) {
    const space = spaces().find(s => s.active);
    const prior = this.returns.get(space?.id);
    if (!prior || !space.tabs.some(t => t.id === prior.tab)) {
      this.statusNotice = "Original tab unavailable. Select a terminal tab and click Nexus to dock.";
      cx.notify();
      return;
    }
    const exact = panes().find(p => p.tab === prior.tab && p.pane === prior.pane && p.terminal === prior.terminal);
    this.tabSpace = null;
    run("tab.select", { id: prior.tab });
    if (exact) run("pane.focus", { pane: exact.pane });
    run("layout.show", { id: "nexus-workspace" });
  }

  async close() {
    if (this.part !== "workspace") return;
    this.flushDrafts();
    if (workspace === this) workspace = null;
    for (const inp of [
      this.projectFilterInput,
      this.detailFolderInput,
      this.taskTitleInput,
      this.taskDueInput,
      this.taskBlockerInput,
      this.inboxFolderInput,
      this.inboxQueryInput,
      this.sourceLabelInput,
      this.projectTitleInput,
      this.projectTaskQueryInput,
      this.knowledgeQueryInput,
      this.knowledgeTitleInput,
      this.knowledgeBodyInput,
      this.outcomeLookupInput,
      this.runtimeRootInput,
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
    this.taskTitleInput = InputState.new({ value: String(this.taskDraft.title || ""), placeholder: "New task title" });
    this.taskTitleInput.on("submit", (_e, cx) => {
      if (!this.editingTaskId && !this.creatingTask) this.quickAddTask(cx);
    });
    this.taskTitleInput.on("change", (_e, innerCx) => {
      this.taskDraft.title = this.taskTitleInput.value();
      this._persistLocalDraft();
      this.notifyViewport(innerCx);
    });
    this.taskDueInput = InputState.new({ value: String(this.taskDraft.due || "") });
    this.taskDueInput.on("change", (_e, innerCx) => {
      this.taskDraft.due = this.taskDueInput.value();
      this._persistLocalDraft();
      this.notifyViewport(innerCx);
    });
    this.taskBlockerInput = InputState.new({ value: String(this.taskDraft.blocker_note || "") });
    this.taskBlockerInput.on("change", (_e, innerCx) => {
      this.taskDraft.blocker_note = this.taskBlockerInput.value();
      this._persistLocalDraft();
      this.notifyViewport(innerCx);
    });
  }

  _bindAuxiliaryInputs() {
    this.projectScroll = ScrollHandle.new();
    this.sourceScroll = ScrollHandle.new();
    this.inboxQueryInput = InputState.new({ placeholder: "Search conversations" });
    this.inboxQueryInput.on("submit", (_e, cx) => this.queryInbox(cx));
    this.inboxFolderInput = InputState.new({ placeholder: "Destination folder or label" });
    this.inboxFolderInput.on("change", (_e, cx) => cx.notify());
    this.projectTitleInput = InputState.new({ value: String(this.projectDraft.title || "") });
    this.projectTitleInput.on("change", (_e, innerCx) => {
      this.projectDraft.title = this.projectTitleInput.value();
      this.notifyViewport(innerCx);
    });
    this.projectTaskQueryInput = InputState.new({ value: String(this.projectTaskQuery || "") });
    this.projectTaskQueryInput.on("change", (_e, innerCx) => {
      this.projectTaskQuery = this.projectTaskQueryInput.value();
      this.tasksPage = 1;
      this.notifyViewport(innerCx);
    });
    this.knowledgeQueryInput = InputState.new({ value: String(this.knowledgeQuery || "") });
    this.knowledgeQueryInput.on("change", (_e, innerCx) => {
      this.knowledgeQuery = this.knowledgeQueryInput.value();
      this.notifyViewport(innerCx);
    });
    this._bindNoteInputs();
    this.outcomeLookupInput = InputState.new({ value: String(this.outcomeLookupQuery || "") });
    this.outcomeLookupInput.on("change", (_e, innerCx) => {
      this.outcomeLookupQuery = this.outcomeLookupInput.value();
      this.notifyViewport(innerCx);
    });
    this.runtimeRootInput = InputState.new({ value: String(this.runtimeRootDraft || "") });
    this.runtimeRootInput.on("change", (_e, innerCx) => {
      this.runtimeRootDraft = this.runtimeRootInput.value();
      this.notifyViewport(innerCx);
    });
  }

  _newDraft() {
    return { project_id: this.selectedProjectId, title: "", priority: 3, state: "open", due: "", blocker_note: "", blocked_by: [] };
  }

  _persistLocalDraft() {
    const draft = this.taskDraft;
    if (!draft.project_id) return;
    this.drafts.set(draft.project_id, draft);
    this.draftsDirty = true;
  }

  // Herdr scopes localStorage by mod + props. Only the layout owner's timer
  // and close callback write the backup, even when input came from a tab.
  flushDrafts() {
    if (!this.draftsDirty) return;
    saveDraftBackup({ tasks: Object.fromEntries(this.drafts), notes: Object.fromEntries(this.notes) });
    this.draftsDirty = false;
  }

  _bindNoteInputs() {
    const draft = this.knowledgeDraft;
    for (const [field, key] of [["title", "knowledgeTitleInput"], ["body", "knowledgeBodyInput"]]) {
      this[key]?.release();
      const input = this[key] = InputState.new({ value: draft[field] });
      input.on("change", (_e, cx) => { draft[field] = input.value(); this.draftsDirty = true; cx.notify(); });
    }
  }

  currentActivity() {
    const val = shared("maven.nexus.activity");
    return this.activities.some(a => a.id === val) ? val : this.fixedProject ? "projects" : "today";
  }

  setActivity(activityId, cx, nested = false) {
    if (this.part !== "workspace" && workspace) return workspace.setActivity(activityId, cx);
    if (!this.activities.some(a => a.id === activityId)) return;
    if (nested) this.remember();
    else if (this.backStack.length) this.clearNavigation();
    if (this.detail) this.closeDetail(cx, nested);
    setShared("maven.nexus.activity", activityId);
    if (canShowWorkspace()) run("layout.show", { id: "nexus-workspace" });
    if (this.part === "workspace" && !this.fixedProject && this.client.isConnected()) {
      cx.spawn(async (innerCx) => {
        try {
          await this.client.request("ui.state.save", {
            view_id: "nexus",
            activity: activityId,
            project_id: this.selectedProjectId,
          });
        } catch {}
        this.notifyViewport(innerCx);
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
      this.notifyViewport(innerCx);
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
      this.notifyViewport(innerCx);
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
    } catch {}
  }

  async _loadActivityData(activity) {
    if (["inventory", "workforce"].includes(activity) && !this.fixedProject && !this.machineList.length) {
      try {
        const session = this.client.sessionId;
        const machines = await this.client.request("machine.list", {});
        if (session === this.client.sessionId) this.machineList = machines.items;
      } catch { /* The remaining projections can still show unnamed devices. */ }
    }
    if (activity === "knowledge" || activity === "inventory") {
      await this._fetchProjectView(activity);
    } else if (activity === "machines") {
      await this._fetchMachinesAndTransport();
    } else if (activity === "activity" && !this.fixedProject) {
      await this._fetchActivityData();
    } else if (activity === "versions" && !this.fixedProject) {
      await loadVersions(this);
    } else if (activity === "settings") {
      await this._fetchSettingsData();
    } else if (activity === "inbox" && !this.fixedProject && this.snapshot?.health?.extensions?.includes("inbox")) {
      await this.loadInbox();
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
        this.archivedIds = new Set(snap.projects.filter(p => p.data.state === "archived").map(p => p.id));
        this.bindingKey = JSON.stringify([snap.workspaces, [...this.archivedIds]]);
        this._clearHiddenProjects(snap);
        this.snapshot = {
          ...prev,
          ...snap,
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
        if (!this._prefsLoaded && !this.fixedProject) {
          this._prefsLoaded = true;
          await this._loadPersistedUiPreferences();
        }
        try {
          const focusRes = await this.client.request("focus.list", {});
          this.focusItems = Array.isArray(focusRes?.items) ? focusRes.items : [];
        } catch {}
        if (!this.fixedProject) {
          try { this.peerStatus = await this.client.request("peer.status", {}); } catch {}
          this._follow(cx);
        }
        const exts = !this.fixedProject && Array.isArray(snap?.health?.extensions) ? snap.health.extensions : [];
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
      if (activity === "knowledge" || activity === "inventory") {
        this.projectView = { activity, pid: this.selectedProjectId, session, error: "Project refresh failed. Refresh to retry." };
      }
      this.statusNotice = `Snapshot error: ${String(err?.message ?? err)}`;
    } finally {
      this._refreshInFlight = false;
      this.busyAction = null;
    }
    this.notifyViewport(cx);
  }

  _tick(cx) {
    this.client.expirePending();
    this.flushDrafts();
    if (this.tabSpace) {
      const active = spaces().find(s => s.active);
      if (active?.id === this.tabSpace && !tabPane(active)) {
        this.returns.delete(active.id);
        this.tabSpace = null;
        run("layout.show", { id: "nexus-workspace" });
      }
    }
    if (this._dirty) {
      this._dirty = false;
      this.notifyViewport(cx);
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
    this._follow(cx);
    if (this._refreshInFlight) return;

    const activity = this.currentActivity();
    if (this._subscribed !== activity) {
      if (this.detail && this.detail.activity !== activity) this.closeDetail(cx);
      if (activity !== "inbox" && this.picker === "inbox") this.picker = null;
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
          this.notifyViewport(innerCx);
        }
      });
      return;
    }

    const now = Date.now();
    if (activity === "inbox" && !this.fixedProject && this.reviewerPollAt <= now) this.pollReviewer(cx);
    if (activity === "inbox" && this.inbox.pollAt && this.inbox.pollAt <= now &&
        !this.inbox.polling && !this.inbox.busy && !this.inbox.loading) {
      this.syncSource(cx, true);
      return;
    }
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
    if (this.detail) this.closeDetail(cx);
    const activity = this.currentActivity();
    if (activity === "versions") return refreshVersions(this, cx);
    if (activity === "inbox") {
      this.inbox.notice = this.inbox.syncNotice = null;
      cx.spawn(async inner => { await this.loadInbox(); this.notifyViewport(inner); });
      return;
    }
    if (activity === "inventory" || activity === "workforce") this.machineList = [];
    this._needsSnapshot = false;
    this._needsReload = false;
    this._forceNextRefresh = false;
    cx.spawn(async (innerCx) => {
      await this._loadInitial(innerCx, { mode: "snapshot" });
    });
  }

  toggleSelect(rec, row, cx) {
    const key = JSON.stringify([rec.project_id, rec.id]);
    if (!this.selectedTasks.delete(key)) {
      this.selectedTasks.set(key, { project_id: rec.project_id, id: rec.id, revision: rec.revision, row });
    }
    this.clearDiscuss(cx);
  }

  pinSelection(cx) {
    this.pinnedTasks = this.pinnedTasks.size ? new Map() : new Map(this.selectedTasks);
    this.clearDiscuss(cx);
  }

  _clearHiddenProjects(snap) {
    const visible = id => snap.projects.some(p => p.id === id) && (this.showArchived || !this.archivedIds.has(id));
    if (!this.fixedProject && this.selectedProjectId && !visible(this.selectedProjectId)) {
      this.scopePinned = false;
      this._switchProject(null, "Project hidden or unavailable");
      this.followKey = null;
    }
    if (this.inboxTargetProjectId && !visible(this.inboxTargetProjectId)) this.inboxTargetProjectId = null;
    for (const tasks of [this.selectedTasks, this.pinnedTasks]) {
      for (const [key, task] of tasks) {
        if (!this.showArchived && this.archivedIds.has(task.project_id)) {
          tasks.delete(key);
          this.discussEpoch++;
          this.discussPreview = this.discussHandoff = null;
        }
      }
    }
  }

  toggleArchived(cx) {
    this.clearNavigation();
    if (this.detail) this.closeDetail(cx);
    this.showArchived = !this.showArchived;
    setShared("maven.nexus.show_archived", this.showArchived);
    this._clearHiddenProjects(this.snapshot);
    this.tasksPage = this.todayTaskPage = this.planPage = this.workforcePage = 1;
    this.followKey = null;
    if (this.currentActivity() === "inventory") this.loadProjectView("inventory", cx);
    cx.notify();
  }

  togglePicker(kind, cx) {
    this.picker = this.picker === kind ? null : kind;
    if (this.picker) {
      this.projectScroll.scroll_to_item(0);
      this.projectFilterInput?.release();
      this.projectFilter = "";
      this.projectFilterInput = InputState.new({ placeholder: "Find a project or workspace" });
      this.projectFilterInput.on("change", (_e, inner) => {
        this.projectFilter = this.projectFilterInput.value();
        this.projectScroll.scroll_to_item(0);
        inner.notify();
      });
    }
    cx.notify();
  }

  _switchProject(pid, note) {
    this.scopeNote = note;
    if (pid === this.selectedProjectId) return;
    if (this.backStack.some(entry => entry.scoped)) this.clearNavigation();
    this.selectedProjectId = pid;
    this.projectView = null;
    if (this.detail?.project !== undefined) this.detail = null;
    this.tasksPage = this.knowPage = this.invPage = 1;
    this.selectedTasks.clear();
    this.pinnedTasks.clear();
    this.discussEpoch++;
    this.discussPreview = this.discussHandoff = null;
    if (this.currentActivity() !== "activity") {
      this.historyTarget = this.undoPreview = null;
      this.recordHistory = [];
    }
    this.taskDraft = this.drafts.get(pid) || this._newDraft();
    this.creatingTask = Boolean(this.taskDraft.creating);
    this.editingTaskId = this.taskDraft.editing ? this.taskDraft.id : null;
    this._bindTaskInputs();
    this.creatingKnowledge = this.notes.has(pid);
    this.knowledgeDraft = this.notes.get(pid) || { title: "", body: "" };
    this._bindNoteInputs();
  }

  selectProject(pid, cx) {
    if (this.fixedProject || (pid && this.snapshot && !this._visible(pid))) return;
    if (this.picker === "inbox") {
      this.inboxTargetProjectId = pid;
    } else {
      if (this.focusContext && !this.scopePinned) this.spaceChoices.set(this.focusContext.spaceKey, pid);
      this.manualKey = this.focusContext?.key;
      this._switchProject(pid, "Manual");
      this._reloadProject(cx);
    }
    this.picker = null;
    cx.notify();
  }

  _visible(id) {
    return this.snapshot?.projects.some(p => p.id === id) &&
      (this.fixedProject ? id === this.fixedProject : this.showArchived || !this.archivedIds.has(id));
  }

  _reloadProject(cx) {
    const activity = this.currentActivity();
    if (activity === "knowledge" || activity === "inventory") this.loadProjectView(activity, cx);
  }

  toggleScopePin(cx) {
    this.scopePinned = !this.scopePinned;
    this.manualKey = this.followKey = null;
    if (!this.scopePinned) this._follow(cx);
    cx.notify();
  }

  _follow(cx) {
    if (this.fixedProject || !this.snapshot || !this.client.isConnected()) return;
    const f = focused();
    if (f?.terminal) {
      const space = spaces().find(s => s.id === f.space);
      const machine = space?.machine ?? null;
      if (space?.tabs && this.returns.get(space.id)?.pane !== f.pane && !tabPane(space, true))
        this.returns.set(space.id, { tab: f.tab, pane: f.pane, terminal: f.terminal });
      const terminal = f.shown || f.terminal;
      const spaceKey = JSON.stringify([this.client.instanceId, machine, f.space]);
      const online = Boolean(space) && (!machine || machines().some(m => m.name === machine && m.layout === "ready"));
      const key = JSON.stringify([spaceKey, f.tab, f.pane, terminal, f.cwd, online]);
      if (key !== this.focusContext?.key) {
        this.focusContext = { key, spaceKey, terminal, cwd: f.cwd, machine, online };
        this.manualKey = null;
      }
    }
    const context = this.focusContext;
    if (!context || this.scopePinned || this.manualKey === context.key) return;
    const key = context.key + this.client.sessionId + this.bindingKey;
    if (key === this.followKey) return;
    this.followKey = key;
    this._switchProject(null, "Resolving workspace…");
    cx.notify();
    const { machine, terminal, cwd, online } = context;
    cx.spawn(async inner => {
      let result;
      try {
        result = !online || !cwd ? { status: "unavailable" }
          : await this.client.request("ui.workspace.resolve", { machine, terminal, cwd });
      } catch { result = { status: "unavailable" }; }
      if (this.followKey !== key || context !== this.focusContext || this.scopePinned || this.manualKey ||
          !this.client.isConnected()) return;
      const { project_id: id, status } = result;
      if ((status === "matched" || status === "archived") && this._visible(id)) {
        this._switchProject(id, "Following terminal");
      } else {
        const remembered = this.spaceChoices.get(context.spaceKey);
        const useChoice = status === "unbound" && this._visible(remembered);
        const labels = { archived: "Archived project hidden", unbound: "Terminal not bound · showing all projects",
          unavailable: "Workspace unavailable", detached: "Workspace detached", ambiguous: "Ambiguous workspace" };
        this._switchProject(useChoice ? remembered : null, useChoice ? "Space selection" : labels[status] || "Select a project");
      }
      this._reloadProject(inner);
      this.notifyViewport(inner);
    });
  }

  changeTextScale(value, cx) {
    setTextScale(value);
    setShared("maven.nexus.textScale", value);
    cx.notify();
  }

  clearNavigation() {
    for (let i = this.backStack.length - 1; i >= 0; i--) {
      const entry = this.backStack[i];
      entry.detailScroll?.release?.();
      if (entry.activityScroll !== this.wsScrolls.activity) {
        this.wsScrolls.activity.release?.();
        this.wsScrolls.activity = entry.activityScroll;
      }
    }
    this.detailScroll?.release?.();
    this.detailScroll = this.detail = null;
    this.backStack.length = 0;
    this.historyTarget = this.undoPreview = null;
    this.recordHistory = [];
  }

  remember() {
    const activity = this.currentActivity();
    // Related records can form cycles. Bound retained histories and native scroll handles.
    if (this.backStack.length === 24) {
      const dropped = this.backStack.shift();
      dropped.detailScroll?.release?.();
      if (dropped.activityScroll !== this.backStack[0].activityScroll) dropped.activityScroll.release?.();
    }
    this.backStack.push({
      activity, detail: this.detail, detailScroll: this.detailScroll,
      history: this.historyTarget, revisions: this.recordHistory, preview: this.undoPreview,
      activityScroll: this.wsScrolls.activity, page: this.actPage,
      session: this.client.sessionId, project: this.selectedProjectId,
      scoped: ["projects", "knowledge", "inventory"].includes(activity) || this.detail?.project !== undefined,
      inbox: activity === "inbox" ? this.inbox : null,
    });
  }

  back(cx) {
    const entry = this.backStack.pop();
    this.closeDetail(cx, true);
    if (!entry || entry.session !== this.client.sessionId || (entry.scoped && entry.project !== this.selectedProjectId)
        || (entry.inbox && entry.inbox !== this.inbox)) {
      this.clearNavigation();
      return;
    }
    setShared("maven.nexus.activity", entry.activity);
    if (this.wsScrolls.activity !== entry.activityScroll) this.wsScrolls.activity.release?.();
    this.wsScrolls.activity = entry.activityScroll;
    this.actPage = entry.page;
    this.historyTarget = entry.history;
    this.recordHistory = entry.revisions;
    this.undoPreview = entry.preview;
    this.detailScroll = entry.detailScroll;
    const detail = entry.detail;
    if (!detail) return;
    const r = detail.record;
    const rows = detail.kind === "task" ? this.snapshot?.tasks : detail.kind === "project" ? this.snapshot?.projects :
      detail.kind === "knowledge" ? this.projectView?.items : null;
    if ((rows && !rows.some(item => item.id === r.id && item.project_id === r.project_id && item.revision === r.revision))
        || (detail.kind === "inbox" && !this.inbox.rows.some(item => item.key === r.key && item.row_revision === r.row_revision))) {
      this.detailScroll?.release?.();
      this.detailScroll = null;
      this.statusNotice = "The item changed or is unavailable. Refresh the list before opening it again.";
      return;
    }
    this.detail = detail;
    if (["task", "project", "knowledge"].includes(detail.kind)) {
      detail.pending = true;
      cx.spawn(async inner => {
        if (!isCurrent(this, detail)) return;
        try {
          const { record } = await this.client.request(`${detail.kind}.get`, { project_id: r.project_id, id: r.id });
          if (!isCurrent(this, detail)) return;
          if (record?.revision !== r.revision || record.id !== r.id || record.project_id !== r.project_id)
            detail.error = "The item changed. Return to the list and refresh.";
        } catch {
          detail.error = "Item unavailable. Return to the list and refresh.";
        }
        detail.pending = false;
        inner.notify();
      });
    }
  }

  openDetail(kind, record, cx, extra = {}) {
    if (!record || !this.client.isConnected()) return;
    this.clearDiscuss(cx);
    const activity = this.currentActivity();
    if (kind === "inbox") {
      if (activity !== "inbox" || this.fixedProject || record.source !== this.inbox.source ||
          !this.inbox.rows.includes(record) || !record.row_revision) return;
      extra = { inbox: this.inbox };
    }
    this.viewportFocus?.focus();
    this.remember();
    this.detailScroll = ScrollHandle.new();
    const scoped = kind === "project" || ["projects", "knowledge", "inventory"].includes(activity);
    const detail = this.detail = {
      kind, record, extra, session: this.client.sessionId, activity,
      project: scoped ? this.selectedProjectId : undefined,
      pending: kind === "machine" || kind === "change" || kind === "inbox",
    };
    this.picker = null;
    this.detailScroll.scroll_to_item(0);
    if (kind === "inbox") {
      this.detailFolderInput?.release();
      this.detailFolderInput = InputState.new({ placeholder: "Destination folder" });
      this.detailFolderInput.on("change", (_e, inner) => inner.notify());
    }
    cx.notify();
    if (!detail.pending) return;
    cx.spawn(async inner => {
      if (!isCurrent(this, detail)) return;
      try { await loadDetail(this, detail); }
      catch { detail.error = "Details unavailable or changed. Return to the list and refresh."; }
      if (!isCurrent(this, detail)) return;
      detail.pending = false;
      inner.notify();
    });
  }

  closeDetail(cx, nested = false) {
    if (!nested) this.clearNavigation();
    else if (this.detailScroll !== this.backStack.at(-1)?.detailScroll) this.detailScroll?.release?.();
    this.detail = this.detailScroll = null;
    this.picker = null;
    this.clearDiscuss(cx);
  }

  focusAgent(record, cx) {
    const match = agents().find(a => a.address === record.address && a.pane === record.pane &&
      a.space === record.space && a.tab === record.tab && a.app === record.app);
    if (match) run("agent.focus", { terminal: match.address });
    else this.statusNotice = "This terminal changed or closed. Refresh Workforce.";
    cx.notify();
  }

  discussItem(detail, cx, target = "nexus") {
    if (!isCurrent(this, detail) || detail.pending || detail.error) return;
    if (detail.kind === "asset") {
      const asset = detail.record;
      if (!asset.revision || (this.fixedProject && target !== "project")) return;
      this._preview({ target_kind: target, project_id: target === "project" ? asset.project_id : null,
        selection_ids: [asset.asset_id] }, cx, [{ kind: "inventory.asset", project_id: asset.project_id,
          id: asset.asset_id, revision: asset.revision }]);
    } else {
      const row = detail.current || detail.record;
      if (!row.id || !row.revision || (this.fixedProject && target !== "project")) return;
      this._preview({ target_kind: target, project_id: target === "project" ? row.project_id : null,
        selection_ids: [row.id], row_numbers: { [row.id]: detail.extra.row || 1 } }, cx, [row]);
    }
  }

  clearProjectTaskQuery(cx) {
    this.projectTaskQuery = "";
    this.tasksPage = 1;
    if (this.projectTaskQueryInput) { try { this.projectTaskQueryInput.release(); } catch {} }
    this.projectTaskQueryInput = InputState.new({ value: "" });
    this.projectTaskQueryInput.on("change", (_e, innerCx) => {
      this.projectTaskQuery = this.projectTaskQueryInput.value();
      this.tasksPage = 1;
      this.notifyViewport(innerCx);
    });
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
        this.notifyViewport(innerCx);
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
        this.statusNotice = `Created project ${title}`;
        await this._loadInitial(innerCx);
      } catch (err) {
        this.statusNotice = `Project create rejected: ${String(err?.message ?? err)}`;
      } finally {
        this.busyAction = null;
      }
      this.notifyViewport(innerCx);
    });
  }

  toggleEditTask(rec, cx) {
    if (this.editingTaskId === rec.id && this.taskDraft.project_id === rec.project_id) {
      this.closeTaskEditor(cx);
    } else {
      if (this.creatingTask || this.editingTaskId || this.taskDraft.title.trim() || this.drafts.has(rec.project_id)) {
        this.statusNotice = "Finish or cancel the existing task draft before editing another task.";
        cx.notify();
        return;
      }
      this.editingTaskId = rec.id;
      this.creatingTask = false;
      this.taskDraft = {
        id: rec.id, project_id: rec.project_id, editing: true, revision: rec.revision,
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

  closeTaskEditor(cx) {
    this.editingTaskId = null;
    this.creatingTask = false;
    this.drafts.delete(this.taskDraft.project_id);
    this.draftsDirty = true;
    this.taskDraft = this._newDraft();
    this._bindTaskInputs();
    cx.notify();
  }

  startNewTask(cx) {
    this.editingTaskId = null;
    this.creatingTask = true;
    const id = `task-${Date.now().toString(36)}`;
    this.taskDraft = { ...this._newDraft(), id, creating: true, title: this.taskDraft.editing ? "" : this.taskDraft.title };
    this._bindTaskInputs();
    this._persistLocalDraft();
    cx.notify();
  }

  quickAddTask(cx) {
    if (!this.client.isConnected() || !this.selectedProjectId || this.taskDraft.project_id !== this.selectedProjectId ||
        this.editingTaskId || !this.taskDraft.title.trim() || this.savingTask) return;
    this.startNewTask(cx);
    this.saveEditedTask({ project_id: this.selectedProjectId, id: this.taskDraft.id, data: {} }, cx);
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
        if (this.detail?.record === rec) this.closeDetail(innerCx);
        this.statusNotice = `Updated task ${rec.id} → ${nextState.replace(/_/g, " ")}`;
        await this._loadInitial(innerCx);
      } catch (err) {
        this.statusNotice = `Update rejected: ${String(err?.message ?? err)}`;
      } finally {
        this.savingTask = false;
        this.busyAction = null;
      }
      this.notifyViewport(innerCx);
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
      this.notifyViewport(innerCx);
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
        if (this.detail?.record === focusRec) this.closeDetail(innerCx);
        this.statusNotice = `Unpinned ${focusRec.data?.title ?? focusRec.id} from Focus`;
        await this._loadInitial(innerCx);
      } catch (err) {
        this.statusNotice = `Focus unpin rejected: ${String(err?.message ?? err)}`;
      }
      this.notifyViewport(innerCx);
    });
  }

  // The selected source owns all lists, picks and callbacks. Replacing it also
  // invalidates old replies when the user switches A → B → A.
  async loadInbox({ sources, page = this.inbox.page, query = this.inbox.query, filter = this.inbox.filter } = {}) {
    const box = this.inbox;
    if (this.fixedProject || !this.client.isConnected() || box.busy || this.currentActivity() !== "inbox") return;
    const request = box.request = {};
    const current = () => this.inbox === box && box.request === request;
    box.loading = true;
    try {
      if (!sources) sources = (await this.client.request("collect.sources", {})).sources;
      if (!current()) return;
      box.sources = sources;
      if (!box.source) box.source = (sources.find(s => s.enabled) || sources[0])?.source;
      const meta = box.meta = sources.find(s => s.source === box.source);
      if (!meta) {
        box.settings = box.pollAt = null;
        box.rows = [];
        box.checked.clear();
        box.pagination = null;
        box.error = box.source ? "Source no longer available. Choose another account." : "";
        if (this.detail?.kind === "inbox") this.detail = null;
        return;
      }
      if (box.settings && box.settings.original.revision !== meta.revision) {
        const { original, enabled } = box.settings;
        if (enabled === original.enabled && this.sourceLabelInput.value() === original.label) {
          this.sourceLabelInput.set_value(meta.label);
          box.settings = { enabled: meta.enabled, original: meta };
        } else {
          box.notice = "Source settings changed elsewhere. Your edits are kept. Cancel and reopen to compare before saving.";
        }
      }
      if (meta.sync?.status === "running") box.pollAt ??= Date.now() + 2500;
      else box.pollAt = undefined;
      const result = await this.client.request("inbox.list", {
        source: box.source, view: "inbox", page, page_size: this.inboxPageSize, query, filter,
      });
      if (!current()) return;
      if (result.source !== box.source || result.rows.some(r => r.source !== box.source || !r.key || !r.row_revision)) {
        throw new Error("Source changed");
      }
      if (!result.rows.length && page > 1 && page > result.pagination.total_pages) {
        return await this.loadInbox({ sources, page: Math.max(1, result.pagination.total_pages), query, filter });
      }
      const detail = this.detail;
      if (detail?.kind === "inbox" || box.checked.size) {
        const revisions = new Map(result.rows.map(row => [row.key, row.row_revision]));
        const changed = detail?.kind === "inbox" && revisions.get(detail.record.key) !== detail.record.row_revision;
        if (changed) detail.error = "Conversation changed. Go back and open it again.";
        const count = box.checked.size;
        for (const [key, revision] of box.checked) if (revisions.get(key) !== revision) box.checked.delete(key);
        if (changed || count !== box.checked.size) box.preview = null;
      }
      box.queuedCount = result.queued_count;
      box.folders = result.folders || [];
      box.rows = result.rows;
      box.pagination = result.pagination;
      box.page = result.pagination.page;
      box.query = query;
      box.filter = filter;
      box.error = "";
    } catch {
      if (current()) box.error = box.pagination ? "Refresh failed. Showing the last available Vault data." :
        "Inbox unavailable. Check the service and source settings, then Refresh.";
    } finally {
      if (current()) box.loading = false;
    }
  }

  toggleCoverage(cx) {
    this.inbox.coverageOpen = !this.inbox.coverageOpen;
    cx.notify();
  }

  chooseSource(meta, cx) {
    if (!this.inbox.sources.includes(meta)) return;
    this.closeDetail(cx);
    const box = this.inbox = newInbox(this.inbox.sources, meta);
    this.inboxTargetProjectId = null;
    this.inboxFolderInput.set_value("");
    this.inboxQueryInput.set_value("");
    this.wsScrolls.inbox.scroll_to_item(0);
    box.loading = true;
    cx.spawn(async inner => {
      if (this.inbox === box) await this.loadInbox();
      inner.notify();
    });
  }

  queryInbox(cx, page = 1, filter = this.inbox.filter, query = this.inboxQueryInput.value().trim()) {
    const box = this.inbox;
    if (box.busy || !box.meta) return;
    box.checked.clear();
    box.preview = box.notice = null;
    this.wsScrolls.inbox.scroll_to_item(0);
    cx.spawn(async inner => {
      if (box !== this.inbox) return;
      const loading = this.loadInbox({ sources: box.sources, page, query, filter });
      inner.notify();
      await loading;
      inner.notify();
    });
  }

  sourceSettings(cx) {
    const box = this.inbox;
    if (box.settings) box.settings = null;
    else if (box.meta) {
      this.sourceLabelInput?.release();
      this.sourceLabelInput = InputState.new({ value: box.meta.label || "", placeholder: "Source label" });
      box.settings = { enabled: box.meta.enabled, original: box.meta };
      box.choosing = false;
    }
    cx.notify();
  }

  saveSource(cx) {
    const box = this.inbox;
    if (!box.settings || box.busy || box.loading || box.error || this.fixedProject ||
        this.client.scope !== "ui.read_write" || !this.client.isConnected()) return;
    const { original, enabled } = box.settings;
    if (original.revision !== box.meta.revision) {
      box.notice = "Settings changed. Cancel and reopen to compare before saving.";
      cx.notify();
      return;
    }
    const label = this.sourceLabelInput.value().trim();
    const args = { source: box.source, expected: original.revision, request_id: makeRequestId("source") };
    if (enabled !== original.enabled) {
      if (!box.meta.supported || box.pollAt || box.polling) return;
      args.enabled = enabled;
    }
    if (label !== original.label) args.label = label;
    if ((!label || label.length > 128) || (args.enabled === undefined && args.label === undefined)) {
      box.notice = !label || label.length > 128 ? "Enter a source label of 1–128 characters." : "No source changes.";
      cx.notify();
      return;
    }
    box.busy = true;
    cx.notify();
    cx.spawn(async inner => {
      try {
        if (this.inbox !== box) return;
        const { sources } = await this.client.request("collect.configure", args);
        if (this.inbox !== box) return;
        box.settings = null;
        box.notice = "Source settings saved.";
        box.busy = false;
        await this.loadInbox({ sources });
      } catch (err) {
        // Only the source service's corrective diagnoses, never raw transport or provider errors.
        const reason = err?.message || "";
        box.notice = args.enabled === true && /^(Account not linked|Check 1Password access|Account mismatch|Collector not ready|Not configured here)\. /.test(reason)
          ? reason : args.enabled === true
            ? "Enable not confirmed. Check this account’s connector link and 1Password access here. Recheck before retrying."
            : "Save not confirmed. Recheck the label and source settings before retrying.";
      } finally {
        box.busy = false;
        inner.notify();
      }
    });
  }

  connectGmail(cx) {
    const box = this.inbox, meta = box.meta;
    if (this.fixedProject || this.currentActivity() !== "inbox" || !meta?.can_connect ||
        box.busy || box.loading || box.error || box.choosing || !this.client.isConnected()) return;
    box.busy = true;
    box.notice = "Connecting with this Mac’s 1Password service account…";
    cx.notify();
    cx.spawn(async inner => {
      let status;
      try {
        if (this.inbox !== box || this.currentActivity() !== "inbox") return;
        status = await this.client.connectGmail(meta.source, meta.revision);
      } catch {
        status = "unknown";
      } finally {
        box.busy = false;
      }
      if (this.inbox !== box) return;
      const messages = {
        linked: "Gmail linked for direct use and collection. Sync Source checks Google and updates Inbox.",
        cancelled: "Connection cancelled. Nothing changed.",
        ambiguous: "Two Password items have the same name. Give the Google item a unique title in 1Password.",
        in_use: "That refresh item is already linked. Choose this account’s dedicated refresh item.",
        missing: "The selected vault needs the original Google OAuth client and this account’s refresh token in separate Password items.",
        mismatch: "Those items don’t match the saved Google profile. Check the OAuth client and refresh item.",
        changed: "The source or 1Password settings changed. Refresh before connecting again.",
        service: "Could not reach the selected MAVEN service. Refresh Nexus before connecting again.",
        workspace: "Could not verify the local Nexus workspace. Check its project binding on this Mac.",
        helper: "The Gmail connection helper did not finish. Refresh to check whether the account was linked.",
        skill: "Could not load the installed Google skill. Check Versions in System & Ops.",
        profile: "Could not verify this account’s saved Google profile. Check the sign-in on this Mac.",
        items: "Could not list Password items. Check the service account’s access to the selected vault.",
        picker: "Vault or item selection did not finish. Check for a selection dialog on this Mac.",
        provider: "1Password could not read both selected Password fields. Check the items and service account permissions.",
        token: "Could not use this Mac’s 1Password service account from Keychain.",
        unavailable: "The saved 1Password access or service configuration is unavailable on this Mac.",
      };
      box.notice = Object.hasOwn(messages, status) ? messages[status] : "Connection outcome unknown. Refresh before retrying.";
      await this.loadInbox();
      inner.notify();
    });
  }

  syncSource(cx, progress = false) {
    const box = this.inbox;
    const meta = box.meta;
    if (box.busy || box.loading || !meta || this.fixedProject || !this.client.isConnected() ||
        this.currentActivity() !== "inbox") return;
    if (box.polling || (progress && !box.pollAt)) return;
    if (!progress && (box.pollAt || box.error || box.choosing || box.settings || this.client.scope !== "ui.read_write" ||
        !meta.can_sync || meta.hold || !meta.enabled || !meta.revision || meta.source !== box.source)) return;
    const session = this.client.sessionId;
    box.polling = true;
    if (!progress) {
      box.syncNotice = "Syncing source…";
      cx.notify();
    }
    cx.spawn(async inner => {
      try {
        if (box !== this.inbox || session !== this.client.sessionId || this.currentActivity() !== "inbox") return;
        const report = progress
          ? await this.client.request("collect.progress", { source: meta.source })
          : await this.client.request("collect.sync", { source: meta.source, expected: meta.revision, request_id: makeRequestId("sync") });
        if (box !== this.inbox || session !== this.client.sessionId || this.currentActivity() !== "inbox") return;
        if (report.source !== meta.source) throw new Error("Source changed");
        if (report.status === "running") {
          box.pollAt = Date.now() + 2500;
          return;
        }
        box.pollAt = undefined;
        if (report.status === "already_running") {
          box.syncNotice = "External sync in progress. Refresh shortly.";
          return;
        }
        const counts = report.changes;
        const changes = counts && (counts.new || counts.changed || counts.deleted)
          ? `${counts.new} new · ${counts.changed} changed · ${counts.deleted} deleted`
          : counts && report.status === "complete" ? "No message changes." : "";
        const gaps = counts?.gaps ? `Coverage gaps this sync: ${counts.gaps}.` : "";
        box.syncNotice = [report.status === "idle" ? "Sync outcome unknown." : `Sync ${report.status}.`,
          changes, gaps, report.reason, report.next_action].filter(Boolean).join(" ");
        if (box.busy || box.loading) this._needsLightReload = true;
        else await this.loadInbox();
      } catch (error) {
        if (box !== this.inbox || session !== this.client.sessionId) return;
        box.pollAt = undefined;
        box.syncNotice = error?.message === "Source changed. Refresh before syncing."
          ? "Source changed. Refresh before syncing."
          : "Sync outcome unknown. Refresh the source status before trying again.";
        box.error = "Last available Vault data shown.";
      } finally {
        box.polling = false;
        this.notifyViewport(inner);
      }
    });
  }

  toggleInboxRow(row, cx) {
    const box = this.inbox;
    if (box.busy || box.loading || box.error) return;
    if (row) {
      if (!box.rows.includes(row)) return;
      if (!box.checked.delete(row.key)) box.checked.set(row.key, row.row_revision);
    } else if (box.checked.size === box.rows.length) box.checked.clear();
    else for (const item of box.rows) box.checked.set(item.key, item.row_revision);
    box.preview = null;
    cx.notify();
  }

  // The service starts, resumes and notifies the reviewer. Adding never moves focus.
  addToReviewer(cx, detail = null) {
    const box = this.inbox;
    const targets = inboxTargets(this, detail).map(({ key, row_revision }) => ({ key, row_revision }));
    if (!targets.length || targets.length > REVIEWER_MAX) return;
    const display = detail || box;
    display.notice = box.notice = null;
    box.busy = true;
    cx.notify();
    cx.spawn(async inner => {
      try {
        const { result, ...status } = await this.client.request("reviewer.add", { source: box.source, targets });
        this.reviewer = status;
        this.reviewerPollAt = Date.now() + 1500;
        display.notice = [
          result.added && `${result.added} added to Inbox Reviewer.`,
          result.updated && `${result.updated} updated in Inbox Reviewer.`,
          result.already && `${result.already} already there.`,
          result.changed && `${result.changed} changed and not added. Refresh, then add again.`,
          result.restricted && `${result.restricted} not added: restricted from AI use.`,
        ].filter(Boolean).join(" ");
      } catch (error) {
        display.notice = `Not confirmed. ${String(error?.message ?? error)}`;
      } finally {
        box.busy = false;
        inner.notify();
      }
    });
  }

  pollReviewer(cx) {
    this.reviewerPollAt = Infinity;
    cx.spawn(async inner => {
      try {
        const status = await this.client.request("reviewer.status", {});
        const changed = JSON.stringify(status) !== JSON.stringify(this.reviewer);
        this.reviewer = status;
        if (changed) this.notifyViewport(inner);
      } catch {
        this.reviewer = null;
      } finally {
        this.reviewerPollAt = Date.now() + 3000;
      }
    });
  }

  openReviewer(cx) {
    const terminal = this.reviewer?.terminal;
    if (agents().some(a => a.address === terminal)) run("agent.focus", { terminal });
    else this.inbox.notice = "The Inbox Reviewer is closed. Add a conversation to reopen it.";
    cx.notify();
  }

  inboxAction(patch, cx, detail = null) {
    const box = this.inbox;
    const targets = inboxTargets(this, detail).map(({ key, row_revision }) => ({ key, row_revision }));
    if (!targets.length) return;
    const args = { source: box.source, targets };
    const display = detail || box;
    display.preview = display.notice = box.notice = null;
    box.busy = true;
    cx.notify();
    cx.spawn(async inner => {
      let saved = false;
      try {
        if (this.inbox !== box || this.currentActivity() !== "inbox" || (detail && !isCurrent(this, detail))) return;
        if (!patch) {
          const result = await this.client.request("inbox.preview", args);
          if (result.source === box.source && (!detail || isCurrent(this, detail))) display.preview = result;
          return;
        }
        await this.client.request("inbox.decide", { ...patch, ...args, request_id: makeRequestId("decide") });
        if (box !== this.inbox) return;
        saved = true;
        if (detail && this.detail === detail) this.closeDetail(inner);
        if (!detail) box.checked.clear();
        box.preview = null;
        box.notice = patch.add_projects ? "Project linked locally." : "Local mail decision saved. Mailbox unchanged.";
      } catch {
        display.notice = patch ? "Decision not confirmed. Refresh and check the selected conversations." :
          "No preview available. Check the queued actions and refresh.";
      } finally {
        box.busy = false;
        if (saved) await this.loadInbox({ sources: box.sources });
        inner.notify();
      }
    });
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
      this.notifyViewport(innerCx);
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

  // One request owner per selection. Replacing it invalidates late replies, even A → B → A.
  async _fetchProjectView(activity) {
    const pid = this.selectedProjectId;
    const view = this.projectView = { activity, pid, session: this.client.sessionId, loading: true };
    const query = this.knowledgeQuery.trim();
    try {
      if (activity === "inventory") {
        [view.global, view.inventory] = await Promise.all([
          this.fixedProject ? null : this.client.request("inventory.global.view", { exclude_archived: !this.showArchived }),
          pid ? this.client.request("inventory.project.view", { project_id: pid }) : null,
        ]);
        if (pid && view.inventory.project_id !== pid) throw new Error("Wrong project");
      } else if (pid) {
        const result = query
          ? await this.client.request("knowledge.search", { project_id: pid, kind: "knowledge", query })
          : await this.client.request("knowledge.list", { project_id: pid });
        view.items = result.items;
        view.query = query;
      }
    } catch {
      view.error = `Could not load ${activity}. Refresh to retry.`;
    } finally {
      view.loading = false;
    }
  }

  loadProjectView(activity, cx) {
    if (!this.client.isConnected()) return;
    cx.spawn(async innerCx => {
      await this._fetchProjectView(activity);
      this.notifyViewport(innerCx);
    });
    cx.notify();
  }

  runKnowledgeSearch(cx) {
    this.knowPage = 1;
    this.loadProjectView("knowledge", cx);
  }

  clearKnowledgeSearch(cx) {
    this.knowledgeQuery = "";
    if (this.knowledgeQueryInput) { try { this.knowledgeQueryInput.release(); } catch {} }
    this.knowledgeQueryInput = InputState.new({ value: "" });
    this.knowledgeQueryInput.on("change", (_e, innerCx) => {
      this.knowledgeQuery = this.knowledgeQueryInput.value();
      this.notifyViewport(innerCx);
    });
    this.runKnowledgeSearch(cx);
  }

  toggleNewKnowledge(cx) {
    this.creatingKnowledge = !this.creatingKnowledge;
    if (this.creatingKnowledge) {
      this.knowledgeDraft = { project_id: this.selectedProjectId, title: "", body: "" };
      this.notes.set(this.selectedProjectId, this.knowledgeDraft);
      this._bindNoteInputs();
    } else this.notes.delete(this.selectedProjectId);
    this.draftsDirty = true;
    cx.notify();
  }

  saveKnowledgeProposal(cx) {
    const title = String(this.knowledgeDraft?.title || "").trim();
    const body = String(this.knowledgeDraft?.body || "").trim();
    const draft = this.knowledgeDraft;
    if (!this.client.isConnected() || !draft.project_id || draft.project_id !== this.selectedProjectId ||
        this.savingKnowledge || !title || !body) return;
    this.savingKnowledge = true;
    const reqId = makeRequestId("know");
    this.busyAction = "Saving knowledge proposal…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("knowledge.save", {
          project_id: draft.project_id,
          id: `know-${Date.now().toString(36)}`,
          data: { title, body, status: "proposed" },
          expected: null,
          request_id: reqId,
        });
        if (this.notes.get(draft.project_id) === draft && draft.title.trim() === title && draft.body.trim() === body) {
          this.notes.delete(draft.project_id);
          this.draftsDirty = true;
          if (this.knowledgeDraft === draft) this.creatingKnowledge = false;
        }
        this.statusNotice = `Saved proposed knowledge: ${title}`;
        if (this.selectedProjectId === draft.project_id && this.currentActivity() === "knowledge") {
          await this._fetchProjectView("knowledge");
        }
      } catch {
        this.statusNotice = "Proposal save not confirmed. Refresh and check before retrying.";
      } finally {
        this.savingKnowledge = false;
        this.busyAction = null;
      }
      this.notifyViewport(innerCx);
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
      this.peerConflicts = pc.items;
    } catch {
      this.peerConflicts = null;
    }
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
        const health = await this.client.request("machine.health", { device_id: targetId });
        if (targetId === this.selectedMachineId) this.machineHealth = health;
      } catch {
        if (targetId === this.selectedMachineId) this.machineHealth = null;
      }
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
      this.notifyViewport(innerCx);
    });
  }

  inspectMachine(deviceId, cx) {
    if (!this.client.isConnected() || !deviceId) return;
    this.selectedMachineId = deviceId;
    this.machineHealth = this.machineDiagnose = null;
    this.busyAction = `Inspecting ${deviceId.slice(0, 10)}…`;
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        const health = await this.client.request("machine.health", { device_id: deviceId });
        if (this.selectedMachineId === deviceId) this.machineHealth = health;
      } catch (err) {
        this.statusNotice = `Machine health failed: ${String(err?.message ?? err)}`;
      } finally {
        this.busyAction = null;
      }
      this.notifyViewport(innerCx);
    });
  }

  diagnoseMachine(deviceId, cx) {
    if (!this.client.isConnected() || !deviceId) return;
    this.busyAction = "Running read-only diagnostics…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        const detail = this.detail;
        const result = await this.client.request("machine.diagnose", { device_id: deviceId });
        if (this.selectedMachineId === deviceId) this.machineDiagnose = result;
        if (detail?.kind === "machine" && detail.record.device_id === deviceId && isCurrent(this, detail)) detail.diagnose = result;
      } catch (err) {
        this.statusNotice = `Machine diagnose failed: ${String(err?.message ?? err)}`;
      } finally {
        this.busyAction = null;
      }
      this.notifyViewport(innerCx);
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
      this.recentJobs = jb.workflows || [];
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
      this.notifyViewport(innerCx);
    });
  }

  inspectRecordHistory(projectId, kind, id, cx) {
    if (!this.client.isConnected() || !kind || !id) return;
    const op = `${kind}.history`;
    this.viewportFocus?.focus();
    this.remember();
    if (this.detail) this.closeDetail(cx, true);
    this.wsScrolls.activity = ScrollHandle.new();
    const target = this.historyTarget = { project_id: projectId, kind, id, loading: true };
    this.recordHistory = [];
    this.undoPreview = null;
    setShared("maven.nexus.activity", "activity");
    const session = this.client.sessionId;
    this.busyAction = `Loading ${kind} history…`;
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        const res = await this.client.request(op, { project_id: projectId, id });
        if (this.historyTarget === target && this.client.sessionId === session) this.recordHistory = res.items;
      } catch {
        target.error = "History unavailable. Open History again to retry.";
      } finally {
        target.loading = false;
        if (this.historyTarget === target || !this.historyTarget) this.busyAction = null;
      }
      this.notifyViewport(innerCx);
    });
  }

  previewUndo(target, beforeRev, afterRev, cx) {
    if (!this.client.isConnected() || !target || !beforeRev || !afterRev) return;
    this.remember();
    if (this.detail) this.closeDetail(cx, true);
    const history = this.historyTarget;
    const session = this.client.sessionId;
    const current = () => this.client.sessionId === session && this.historyTarget === history &&
      history?.id === target.id && history.project_id === target.project_id && history.kind === target.kind;
    this.busyAction = "Previewing undo…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        // Request server-side field-level undo preview (NEVER passes 'preview' token).
        const result = await this.client.request("activity.undo", {
          project_id: target.project_id,
          kind: target.kind,
          id: target.id,
          before: beforeRev.revision,
          after: afterRev.revision,
        });
        if (current()) this.undoPreview = result;
      } catch {
        if (!current()) return;
        // Fallback to exact local read-only field diff if runtime UI channel hasn't enabled activity.undo preview yet.
        const currentRev = this.recordHistory[this.recordHistory.length - 1] || afterRev;
        this.undoPreview = computeLocalUndoDiff(target, beforeRev, afterRev, currentRev);
      } finally {
        this.busyAction = null;
      }
      this.notifyViewport(innerCx);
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
      this.notifyViewport(innerCx);
    });
  }

  // --- Settings workflows ---

  toggleAccess(access, cx) {
    if (!this.client.isConnected() || this.client.scope !== "ui.read_write" ||
        access !== this.access || access?.session !== this.client.sessionId ||
        access.saving || !access.policy?.vault_id) return;
    const { session, policy: expected } = access;
    const mode = expected.mode === "service" ? "disabled" : "service";
    // Invalidate reads and clicks from the previous rendering before dispatch.
    const pending = this.access = { session, policy: expected, saving: true };
    const current = () => pending === this.access && session === this.client.sessionId;
    cx.notify();
    cx.spawn(async innerCx => {
      try {
        if (!current()) return;
        const policy = await this.client.request("secret.access.set", {
          mode, expected, request_id: makeRequestId("access"),
        });
        if (current()) this.access = { session, policy, notice: "Saved on this device." };
      } catch (err) {
        if (current()) this.access = {
          session,
          notice: err?.message?.startsWith("1Password access changed")
            ? "Access changed elsewhere. Nothing saved. Refresh Settings to see current access."
            : "Could not confirm the change. Refresh Settings to check current access.",
        };
      } finally {
        this.notifyViewport(innerCx);
      }
    });
  }

  async _fetchSettingsData() {
    if (this.fixedProject) return;
    const session = this.client.sessionId;
    const previous = this.access;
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
      const { sources } = await this.client.request("collect.sources", {});
      data.sourceCount = sources.length;
    } catch {}
    try { data.recoveryAuthority = await this.client.request("recovery.authority.status", {}); } catch {}
    try { data.secretStoreStatus = await this.client.request("secret.os_store.status", {}); } catch {}
    try { data.localBindingReadiness = await this.client.request("local_binding.readiness", {}); } catch {}
    try { data.mailAdapterReadiness = await this.client.request("mail_adapter.readiness", {}); } catch {}
    try { data.templatesInfo = await this.client.request("ui.templates.info", { kind: "all" }); } catch {}
    if (session !== this.client.sessionId) return;
    this.settingsData = data;
    if (previous !== this.access || (previous?.session === session && previous.saving)) return;
    let policy;
    try { policy = await this.client.request("secret.access.get", {}); } catch {}
    if (session === this.client.sessionId && previous === this.access && data === this.settingsData) {
      this.access = policy ? { session, policy } : null;
    }
  }

  loadSettingsView(cx) {
    if (!this.client.isConnected()) return;
    this.busyAction = "Loading settings…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this._fetchSettingsData();
      } finally {
        this.busyAction = null;
      }
      this.notifyViewport(innerCx);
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
      this.notifyViewport(innerCx);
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
        this.notifyViewport(innerCx);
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
    if (!this.client.isConnected() || this.savingTask || this.taskDraft.project_id !== rec.project_id) return;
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
    // task.save merges fields; omitting a cleared field would restore its old value.
    const due = this.taskDraft.due.trim();
    if (due || nextData.due) nextData.due = due || null;
    const note = this.taskDraft.blocker_note.trim();
    if (note || nextData.blocker_note) nextData.blocker_note = note;
    if (this.taskDraft.blocked_by.length || nextData.blocked_by) nextData.blocked_by = [...this.taskDraft.blocked_by];
    const draft = this.taskDraft;
    const submitted = JSON.stringify(draft);
    const payload = {
      project_id: rec.project_id,
      id: rec.id,
      data: nextData,
      expected: draft.revision ?? null,
      request_id: reqId,
    };
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("task.save", payload);
        this.pendingMutationReqId = null;
        if (JSON.stringify(draft) !== submitted) {
          this.statusNotice = "Saved the submitted version. Your newer draft is still open.";
          await this._loadInitial(innerCx);
          return;
        }
        if (this.detail?.record === rec) this.closeDetail(innerCx);
        if (this.drafts.get(payload.project_id) === draft) {
          this.drafts.delete(payload.project_id);
          this.draftsDirty = true;
        }
        if (this.taskDraft === draft) {
          this.editingTaskId = null;
          this.creatingTask = false;
          this.taskDraft = this._newDraft();
          this._bindTaskInputs();
        }
        this.statusNotice = `Saved task ${nextData.title}`;
        await this._loadInitial(innerCx);
      } catch (err) {
        this.statusNotice = `Save rejected: ${String(err?.message ?? err)}`;
      } finally {
        this.savingTask = false;
        this.busyAction = null;
      }
      this.notifyViewport(innerCx);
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
      this.notifyViewport(innerCx);
    });
  }

  previewDiscuss(targetKind, projectId, cx) {
    const tasks = [...(this.pinnedTasks.size ? this.pinnedTasks : this.selectedTasks).values()];
    if (!tasks.length || (targetKind === "project" && (!projectId || tasks.some(t => t.project_id !== projectId)))) return;
    this._preview({ target_kind: targetKind, project_id: projectId, selection_ids: tasks.map(t => t.id),
      row_numbers: Object.fromEntries(tasks.map(t => [t.id, t.row])) }, cx, tasks);
  }

  _preview(args, cx, tasks = null) {
    this.clearDiscuss(cx);
    const epoch = this.discussEpoch;
    const session = this.client.sessionId;
    cx.spawn(async inner => {
      try {
        const preview = await this.client.request("ui.discuss.preview", args);
        if (epoch !== this.discussEpoch || session !== this.client.sessionId) return;
        if (tasks && (preview.selection.length !== tasks.length || tasks.some((task, i) => {
          const item = preview.selection[i];
          return item.kind !== (task.kind || "task") || item.project_id !== task.project_id || item.id !== task.id || item.revision !== task.revision;
        }))) throw new Error("Selection changed or is ambiguous. Refresh and reselect.");
        this.discussPreview = preview;
      } catch (err) {
        if (epoch === this.discussEpoch) this.statusNotice = `Discuss preview failed: ${String(err?.message ?? err)}`;
      }
      inner.notify();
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
        const handoff = await this.client.request("ui.discuss.request", {
          request_id: makeRequestId("disc"),
          target_kind: p.target_kind,
          project_id: p.project_id,
          selection_ids: p.selection_ids,
          row_numbers: rowMap,
          note: p.note || "",
          expected_preview_digest: p.preview_digest,
        });
        if (this.discussPreview === p) this.discussHandoff = handoff;
      } catch (err) {
        if (this.discussPreview === p) this.statusNotice = `Discuss handoff rejected: ${String(err?.message ?? err)}`;
      }
      this.notifyViewport(innerCx);
    });
  }

  clearDiscuss(cx) {
    this.discussEpoch++;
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
        div().text_size(textSize(12)).font_semibold().text_color(t.accent).truncate().child("MAVEN // NEXUS")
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

    const mainActs = this.activities.slice(0, 7);
    const sysActs = this.activities.slice(7);

    return v_flex().id("nx-nav").size_full().min_h(0).px(narrow ? 4 : 8).py(6).gap(6)
      .overflow_y_scrollbar().mode("hover").track_scroll(this.scroll)
      .when(!narrow, el => el.child(div().px(6).text_size(textSize(10.5)).font_semibold().text_color(t.dim).child("NEXUS")))
      .children(mainActs.map(act => {
        const isAct = active === act.id;
        return h_flex().id(`nav-${act.id}`).h(28).px(narrow ? 0 : 8).gap(8).items_center()
          .when(narrow, el => el.justify_center())
          .rounded(6).when(isAct, el => el.bg(t.selected))
          .text_color(isAct ? t.accent : t.muted)
          .hover(s => s.bg(t.hover).text_color(t.foreground)).cursor_pointer()
          .tooltip(act.label)
          .on_click((_e, cx) => this.setActivity(act.id, cx))
          .child(div().text_size(textSize(12)).child(act.glyph))
          .when(!narrow, el => el.child(div().flex_1().min_w(0).truncate().text_size(textSize(12.5)).child(act.label)));
      }))
      .when(!narrow, el => el.child(
        h_flex().id("nav-sys-toggle").h(24).px(6).mt(4).items_center().justify_between().text_size(textSize(10.5)).font_semibold().text_color(t.dim).cursor_pointer()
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
          .child(div().text_size(textSize(12)).child(act.glyph))
          .when(!narrow, el => el.child(div().flex_1().min_w(0).truncate().text_size(textSize(12)).child(act.label)));
      })))
      .when(!narrow, el => el.child(div().mt(6).px(6).text_size(textSize(10.5)).font_semibold().text_color(t.dim).child("SPACES")))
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
              .child(div().text_size(textSize(11)).child(collapsed ? "▸" : "▾"))
              .child(div().flex_1().min_w(0).truncate().font_semibold().text_size(textSize(11.5))
                .child(narrow ? label.slice(0, 3) : label))
              .when(!narrow, el => el.child(div().text_size(textSize(10.5)).text_color(t.dim).child(String(group.length)))))
            .when(!narrow, el => el.child(
              div().id(`nx-new-space-${machine || ""}`).px(6).rounded(4).text_size(textSize(14)).text_color(t.muted)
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
              .child(div().text_size(textSize(11)).text_color(sp.active ? t.accent : t.dim).child(machine ? "◇" : "●"))
              .when(!narrow, el => el.child(div().flex_1().min_w(0).truncate().text_size(textSize(12)).child(sp.name)))
          ));
      }))
      .when(!narrow, el => el.child(div().h(1).my(4).bg(t.border)))
      .when(!narrow, el => el.child(
        h_flex().px(6).items_center().justify_between()
          .child(div().text_size(textSize(10.5)).font_semibold().text_color(t.dim).child(`AGENTS (${filteredAgents.length})`))
          .child(h_flex().gap(3).children(["all", "local", "remote"].map(f =>
            div().id(`mf-${f}`).px(4).rounded(4).text_size(textSize(10))
              .when(this.machineFilter === f, el => el.bg(t.selected))
              .text_color(this.machineFilter === f ? t.accent : t.dim)
              .cursor_pointer().on_click((_e, cx) => { this.machineFilter = f; cx.notify(); }).child(f)
          )))
      ))
      .when(!narrow, el => el.children(filteredAgents.slice(0, 12).map(a =>
        h_flex().id(`nx-ag-${a.address}`).h(24).px(8).gap(6).items_center().rounded(5)
          .text_color(t.muted).hover(s => s.bg(t.hover).text_color(t.foreground)).cursor_pointer()
          .on_click(() => run("agent.focus", { terminal: a.address }))
          .child(div().text_size(textSize(10)).text_color(t[a.status] ?? t.dim).child("●"))
          .child(div().flex_1().min_w(0).truncate().text_size(textSize(11.5)).child(`${a.space_name}: ${a.tab_name}`))
          .child(div().text_size(textSize(10)).text_color(t.dim).child(a.status))
      )));
  }

  renderFooter(t, narrow) {
    return h_flex().size_full().px(narrow ? 4 : 10).items_center().justify_between()
      .border_t(1).border_color(t.border)
      .when(!narrow, el => el.child(div().text_size(textSize(11)).text_color(t.dim).child("Local Runtime")))
      .child(pillButton(t, "nx-foot-pal", "⌘", () => run("app.palette"), { hint: "Open command palette" }));
  }

  renderWorkspace(t, handle = this.handle, inTab = false) {
    this.viewportFocus = handle;
    const lOpts = layoutOptions() || {};
    const density = lOpts.density || "comfortable";
    const m = densityMetrics(density);
    const activity = this.currentActivity();
    const liveAgents = agents();
    const discussBanner = renderDiscussBanner(this, t, m);
    const inFlight = this.client.inFlight();
    const progressText = this.busyAction || (inFlight > 0 ? `${inFlight} request(s) in flight…` : null);
    const tProg = summarizeTransportProgress(this.peerStatus);
    const affected = !this.fixedProject && tProg?.firstIssue;
    this.routeMachines = affected ? machines() : [];
    const issue = affected && routeIssue(this, affected);
    const transportPill = !tProg
      ? null
      : tProg.integrityState === "failed"
        ? { status: "failed", label: "INTEGRITY FAILED" }
        : tProg.integrityState === "checking"
          ? { status: "connecting", label: `INTEGRITY ${tProg.integrityChecked}${tProg.integrityThrough ? `/${tProg.integrityThrough}` : ""}` }
          : issue
            ? { status: "held", label: issue.label + (tProg.failedRoutes > 1 ? ` +${tProg.failedRoutes - 1}` : ""), peer: affected }
            : tProg.remaining > 0
              ? { status: "connecting", label: `SYNC ${tProg.pct}% (${tProg.remaining} left)` }
              : null;
    const retryInSec = !this.client.isConnected() && this._nextReconnectAt > Date.now()
      ? Math.max(1, Math.ceil((this._nextReconnectAt - Date.now()) / 1000))
      : 0;

    const detail = this.detail && isCurrent(this, this.detail) ? this.detail : null;
    let body;
    if (detail) body = renderDetail(this, t, m, detail);
    else switch (activity) {
      case "inbox": body = renderInboxView(this, t, m); break;
      case "calendar": body = renderCalendarView(this, t, m); break;
      case "projects": body = renderProjectsView(this, t, m); break;
      case "knowledge": body = renderKnowledgeView(this, t, m); break;
      case "inventory": body = renderInventoryView(this, t, m); break;
      case "workforce": body = renderWorkforceView(this, t, m, liveAgents); break;
      case "machines": body = renderMachinesView(this, t, m); break;
      case "activity": body = renderActivityView(this, t, m); break;
      case "health": body = renderHealthView(this, t, m); break;
      case "versions": body = renderVersionsView(this, t, m); break;
      case "settings": body = renderSettingsView(this, t, m, lOpts); break;
      default: body = renderTodayView(this, t, m); break;
    }

    return v_flex().id("nx-workspace").track_focus(handle)
      .on_size_change(({ width, height }, cx) => {
        const compact = width < 560;
        if (this.compactHeader !== compact || this.panelHeight !== height) {
          this.compactHeader = compact;
          this.panelHeight = height;
          cx.notify();
        }
      })
      .on_key_down((e, cx) => {
        if (e.key === "r" && e.modifiers?.control) { this.refreshSnapshot(cx); cx.stop_propagation(); }
        if (e.key === "escape" && this.picker) { this.togglePicker(this.picker, cx); cx.stop_propagation(); }
        else if (e.key === "escape" && (detail || this.backStack.length)) { this.back(cx); cx.stop_propagation(); }
      })
      .size_full().min_h(0).bg(t.background).text_color(t.foreground)
      .child(h_flex().min_h(40).py(5).flex_wrap().flex_none().px(m.pad).gap(6).items_center().justify_between()
        .bg(t.chrome).border_b(1).border_color(t.border)
        .child(h_flex().flex_wrap().max_w_full().min_w(0).gap(6).items_center()
          .child(div().flex_none().text_size(textSize(12.5)).font_semibold().text_color(t.accent).child(this.compactHeader ? "NEXUS" : "MAVEN // NEXUS"))
          .child(this.client.isConnected() && (!this._fresh || this._subscribed !== activity)
            ? statusBadge(t, "partial", "REFRESHING")
            : statusBadge(t, this.client.status))
          .when(Boolean(transportPill), el => el.child(
            transportPill.peer ? pillButton(t, "nx-route", transportPill.label, (_e, cx) => {
              if (this.peerStatus?.peers.includes(transportPill.peer)) this.openDetail("peer", transportPill.peer, cx);
            }, { hint: issue.remedy, disabled: !this.client.isConnected() }).text_color(t.blocked)
              : statusBadge(t, transportPill.status, transportPill.label)
          ))
          .when(Boolean(progressText), el => el.child(
            div().px(7).py(2).rounded(5).bg(t.raised).text_size(textSize(11)).text_color(t.working).child(`◐ ${progressText}`)
          ))
          .when(!this.client.isConnected() && retryInSec > 0, el => el.child(
            div().text_size(textSize(11)).text_color(t.dim).child(`Retry in ${retryInSec}s`)
          )))
        .child(h_flex().max_w_full().flex_wrap().gap(6).items_center()
          .when(!this.fixedProject && (this.archivedIds.size > 0 || this.showArchived), el => el.child(
            pillButton(t, "nx-show-archived", this.showArchived ? "Hide archived" : "Show archived",
              (_e, cx) => this.toggleArchived(cx), { primary: this.showArchived, disabled: !this.snapshot })
          ))
          .when(!this.client.isConnected(), el => el.child(
            pillButton(t, "nx-reconnect", "Reconnect", (_e, cx) => this.reconnectNow(cx), { primary: true })
          ))
          .when(this.client.isConnected() || !this.compactHeader, el => el.child(
            pillButton(t, "nx-refresh", this.compactHeader ? "↻" : "Refresh", (_e, cx) => this.refreshSnapshot(cx), { hint: "Refresh Nexus" })
          ))
          .when(!inTab, el => el.child(pillButton(t, "nx-focus-term", this.compactHeader ? "←" : "Focus terminal",
            () => run("pane.go", { direction: "left" }), { hint: "Return focus to native terminal pane" })))
          .child(pillButton(t, "nx-placement", inTab ? "Dock" : "Open in tab",
            (_e, cx) => inTab ? this.dock(cx) : this.openTab(cx)))))
      .child(renderProjectPicker(this, t, m, activity))
      .when(Boolean(this.statusNotice), el => el.child(
        h_flex().px(m.pad).py(5).bg(t.raised).border_b(1).border_color(t.border).justify_between().items_center()
          .child(div().text_size(textSize(11.5)).text_color(t.foreground).child(this.statusNotice))
          .child(pillButton(t, "nx-notice-dismiss", "×", (_e, cx) => { this.statusNotice = null; cx.notify(); }))
      ))
      .when(Boolean(detail || this.backStack.length), el => el.child(h_flex().flex_none().px(m.pad).py(4).gap(7).items_center()
        .child(pillButton(t, "detail-close", "← Back", (_e, cx) => this.back(cx)))
        .child(div().text_size(textSize(12)).text_color(t.muted).truncate().child(detail ? detail.extra.title || "Item details" :
          this.historyTarget ? "Revision history" : "Return to previous view"))))
      .child(div().flex_1().min_h(0).relative()
        .child(v_flex().id(detail ? "nx-detail" : "nx-ws-scroll").absolute().inset_0().p(m.pad).gap(m.gap + 2)
          .overflow_y_scroll().track_scroll(detail ? this.detailScroll : this.wsScrolls[activity] || this.wsScroll)
          .when(Boolean(detail), el => el.child(div().h(1).flex_none()))
          .when(Boolean(discussBanner), el => el.child(discussBanner.flex_none()))
          .child(body.flex_none()))
        .child(Scrollbar.vertical(detail ? "nx-detail" : "nx-ws-scroll").absolute().inset_0()));
  }

  render() {
    const t = theme();
    const root = layout();
    setTextScale(shared("maven.nexus.textScale"));
    if (this.part === "tab") {
      const side = findNode(root, "nexus-workspace");
      if (!side || !workspace) return div().child("Open the MAVEN Nexus layout to use this tab.");
      workspace.tabSpace = spaces().find(s => s.active)?.id;
      if (!side.hidden) run("layout.hide", { id: "nexus-workspace" });
      return workspace.renderWorkspace(t, this.handle, true);
    }
    const sidebar = findNode(root, "sidebar");
    const narrow = (sidebar?.size?.px ?? 268) < 140;
    if (this.part === "top") return this.renderTop(t, narrow);
    if (this.part === "nav") return this.renderNav(t, narrow);
    if (this.part === "foot") return this.renderFooter(t, narrow);
    return this.renderWorkspace(t);
  }
}
