// Lightweight collapsible MAVEN project companion mod (HL-02).
// Explicitly bound to a verified project_id (NEVER guessed from Herdr space title).
// Provides project-scoped Tasks (with quick-add, state cycle, focus pin, discuss preview),
// Knowledge search/list, and Project Inventory health & locations.
// Hiding returns the space to normal terminal use without disturbing terminals.
// Zero per-repaint exec; OS helper ui-ticket runs only on connect/reconnect.

import { View, div } from "gpui-kit";
import { h_flex, v_flex, Input, InputState, ScrollHandle } from "gpui-base";
import { checking, layoutOptions, nextCommand, props, run, shared, spaces, theme, window } from "herdr";
import { CompanionClient, makeRequestId } from "./protocol.js";

const BINDINGS_KEY = "maven.companion.space_bindings.v1";

function loadBindings() {
  try {
    const parsed = JSON.parse(localStorage.getItem(BINDINGS_KEY) ?? "{}");
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
  } catch {}
  return {};
}

function saveBindings(map) {
  if (checking()) return;
  try {
    localStorage.setItem(BINDINGS_KEY, JSON.stringify(map));
  } catch {}
}

export default class MavenCompanion extends View {
  init(_props, cx) {
    const opts = props() ?? {};
    this.handle = cx.focus_handle();
    this.scroll = ScrollHandle.new();
    this.explicitPropProjectId = typeof opts.projectId === "string" && opts.projectId.trim() ? opts.projectId.trim() : null;
    this.bindings = loadBindings();
    this.projects = [];
    this.tasks = [];
    this.knowledge = [];
    this.inventory = null;
    this.workspaces = [];
    this.selectedTaskIds = new Set();
    this.discussPreview = null;
    this.discussHandoff = null;
    this.newTaskTitle = "";
    this.knowledgeQuery = "";
    this.busyAction = null;
    this.notice = null;
    this.reconnectDelayMs = 1500;
    this._nextReconnectAt = 0;
    this._refreshInFlight = false;
    this._lastFetchAt = 0;
    this.minRefreshIntervalMs = 2500;
    this.reloadCount = 0;
    this.tasksPage = 1;
    this.tasksPageSize = 50;
    this.section = "tasks"; // tasks | knowledge | inventory

    this._bindInputs();

    this.client = new CompanionClient({
      runtimeRoot: opts.runtimeRoot,
      helperBin: opts.helperBin,
      projectId: this.currentProjectId(),
      onState: () => {
        if (!this.client.isConnected()) this._fresh = false;
        this._dirty = true;
      },
      onEvent: (ev) => {
        if (ev.kind === "gap") {
          this._needsReload = true;
          this._forceReload = true;
        } else if (ev.kind === "changed") {
          this._needsReload = true;
        }
        this._dirty = true;
      },
    });

    if (checking()) return;

    cx.spawn(async (innerCx) => {
      for (;;) {
        const cmd = await nextCommand();
        if (cmd === "focus") this.handle.focus();
        else if (cmd === "refresh") this.reload(innerCx);
        innerCx.notify();
      }
    });

    this.connectAndLoad(cx);
    cx.timer.every(600, (innerCx) => this._tick(innerCx));
  }

  _bindInputs() {
    this.newTaskInput = InputState.new({ value: "" });
    this.newTaskInput.on("change", (_e, innerCx) => {
      this.newTaskTitle = this.newTaskInput.value();
      innerCx.notify();
    });
    this.knowledgeSearchInput = InputState.new({ value: "" });
    this.knowledgeSearchInput.on("change", (_e, innerCx) => {
      this.knowledgeQuery = this.knowledgeSearchInput.value();
      innerCx.notify();
    });
  }

  async close() {
    for (const inp of [this.newTaskInput, this.knowledgeSearchInput]) {
      if (inp) { try { inp.release(); } catch {} }
    }
    if (this.client) await this.client.close();
  }

  activeSpaceId() {
    return spaces().find(s => s.active)?.id ?? null;
  }

  currentProjectId() {
    if (this.explicitPropProjectId) return this.explicitPropProjectId;
    const fromShared = shared("maven.companion.selected_project");
    if (typeof fromShared === "string" && fromShared.trim()) return fromShared.trim();
    const spaceId = this.activeSpaceId();
    if (spaceId && typeof this.bindings[spaceId] === "string") return this.bindings[spaceId];
    return null;
  }

  bindCurrentSpace(projectId, cx) {
    const spaceId = this.activeSpaceId();
    if (spaceId) {
      if (projectId) this.bindings[spaceId] = projectId;
      else delete this.bindings[spaceId];
      saveBindings(this.bindings);
    }
    this.selectedTaskIds.clear();
    this.tasksPage = 1;
    this.discussPreview = null;
    this.discussHandoff = null;
    this.section = "tasks";
    this._tick(cx);
    cx.notify();
  }

  reconnectNow(cx) {
    this.reconnectDelayMs = 1500;
    this._nextReconnectAt = 0;
    this.connectAndLoad(cx, true);
  }

  connectAndLoad(cx, force = false) {
    if (this._connecting) return;
    this._connecting = true;
    this.busyAction = "Connecting…";
    this._nextReconnectAt = Date.now() + this.reconnectDelayMs;
    this.reconnectDelayMs = Math.min(this.reconnectDelayMs * 2, 15000);
    cx.spawn(async (innerCx) => {
      try {
        const pid = this.currentProjectId();
        if (pid !== this.client.boundProjectId) await this.client.rebind(pid);
        if (force) await this.client.forceReconnect();
        else await this.client.connect();
        if (this.client.isConnected()) {
          this.reconnectDelayMs = 1500;
          this._nextReconnectAt = 0;
          await this._fetchData(innerCx);
        }
      } finally {
        this._connecting = false;
        this.busyAction = null;
        innerCx.notify();
      }
    });
  }

  async _fetchData(cx) {
    if (this._refreshInFlight) return;
    const session = this.client.sessionId;
    const pid = this.client.boundProjectId;
    this._refreshInFlight = true;
    this.busyAction = "Syncing project…";
    try {
      const projRes = await this.client.request("project.list", {});
      const taskRes = pid ? await this.client.request("task.list", { project_id: pid }) : null;
      if (session !== this.client.sessionId || pid !== this.currentProjectId()) return;
      this.projects = Array.isArray(projRes?.items) ? projRes.items : [];
      this.tasks = Array.isArray(taskRes?.items) ? taskRes.items : [];
      this.reloadCount += 1;
      this._lastFetchAt = Date.now();
      if (pid && this.section === "knowledge") {
        await this._fetchKnowledge(pid);
      } else if (pid && this.section === "inventory") {
        await this._fetchInventory(pid);
      }
      this._fresh = true;
      this.notice = null;
    } catch (err) {
      if (session !== this.client.sessionId) return;
      this._fresh = false;
      this.notice = String(err?.message ?? err);
    } finally {
      this._refreshInFlight = false;
      this.busyAction = null;
    }
    cx.notify();
  }

  async _fetchKnowledge(pid) {
    try {
      const q = String(this.knowledgeQuery || "").trim();
      const res = q
        ? await this.client.request("knowledge.search", { project_id: pid, query: q })
        : await this.client.request("knowledge.list", { project_id: pid });
      this.knowledge = Array.isArray(res?.items) ? res.items : [];
    } catch {}
  }

  async _fetchInventory(pid) {
    try {
      this.inventory = await this.client.request("inventory.project.view", { project_id: pid });
    } catch {}
    try {
      const ws = await this.client.request("workspace.list", { project_id: pid });
      this.workspaces = Array.isArray(ws?.items) ? ws.items : [];
    } catch {}
  }

  setSection(sec, cx) {
    this.section = sec;
    if (this.client.isConnected() && this.client.boundProjectId) {
      const pid = this.client.boundProjectId;
      cx.spawn(async (innerCx) => {
        if (sec === "knowledge") await this._fetchKnowledge(pid);
        else if (sec === "inventory") await this._fetchInventory(pid);
        innerCx.notify();
      });
    }
    cx.notify();
  }

  reload(cx) {
    if (!this.client.isConnected()) {
      this.connectAndLoad(cx);
      return;
    }
    cx.spawn(async (innerCx) => {
      await this._fetchData(innerCx);
    });
  }

  toggleSelectTask(id, cx) {
    if (this.selectedTaskIds.has(id)) this.selectedTaskIds.delete(id);
    else this.selectedTaskIds.add(id);
    this.discussPreview = null;
    cx.notify();
  }

  quickAddTask(cx) {
    const title = String(this.newTaskTitle || "").trim();
    const pid = this.client.boundProjectId;
    if (!this.client.isConnected() || !pid || !title) return;
    this.busyAction = "Adding task…";
    cx.notify();
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("task.save", {
          project_id: pid,
          id: `task-${Date.now().toString(36)}`,
          data: { title, state: "open", priority: 3 },
          expected: null,
          request_id: makeRequestId("cadd"),
        });
        this.newTaskTitle = "";
        if (this.newTaskInput) { try { this.newTaskInput.release(); } catch {} }
        this.newTaskInput = InputState.new({ value: "" });
        this.newTaskInput.on("change", (_e, c2) => {
          this.newTaskTitle = this.newTaskInput.value();
          c2.notify();
        });
        await this._fetchData(innerCx);
      } catch (err) {
        this.notice = `Add rejected: ${String(err?.message ?? err)}`;
      } finally {
        this.busyAction = null;
      }
      innerCx.notify();
    });
  }

  cycleTaskState(rec, cx) {
    if (!this.client.isConnected()) return;
    const states = ["open", "in_progress", "blocked", "completed"];
    const cur = String(rec.state ?? rec.data?.state ?? "open");
    const next = states[(states.indexOf(cur) + 1) % states.length];
    const prio = typeof rec.data?.priority === "number" && Number.isInteger(rec.data.priority) ? rec.data.priority : 3;
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("task.save", {
          project_id: rec.project_id,
          id: rec.id,
          data: { ...(rec.data || {}), state: next, priority: prio },
          expected: rec.revision ?? null,
          request_id: makeRequestId("ctask"),
        });
        await this._fetchData(innerCx);
      } catch (err) {
        this.notice = `Save rejected: ${String(err?.message ?? err)}`;
        innerCx.notify();
      }
    });
  }

  pinTaskToFocus(rec, cx) {
    if (!this.client.isConnected() || !rec?.project_id) return;
    cx.spawn(async (innerCx) => {
      try {
        await this.client.request("focus.save", {
          project_id: rec.project_id,
          id: `focus-${rec.id}`,
          data: { task: rec.id, title: String(rec.data?.title ?? rec.id), active: true },
          expected: null,
          request_id: makeRequestId("cfoc"),
        });
        this.notice = `Pinned ${rec.data?.title ?? rec.id} to Focus`;
      } catch (err) {
        this.notice = `Focus pin rejected: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  previewProjectDiscuss(cx) {
    const pid = this.client.boundProjectId;
    if (!this.client.isConnected() || !pid || this.selectedTaskIds.size === 0) return;
    cx.spawn(async (innerCx) => {
      try {
        this.discussPreview = await this.client.request("ui.discuss.preview", {
          target_kind: "project",
          project_id: pid,
          selection_ids: [...this.selectedTaskIds],
          view_id: `companion:${pid}`,
        });
        this.discussHandoff = null;
      } catch (err) {
        this.notice = `Discuss preview failed: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  confirmProjectDiscuss(cx) {
    if (!this.client.isConnected() || !this.discussPreview) return;
    const p = this.discussPreview;
    cx.spawn(async (innerCx) => {
      try {
        this.discussHandoff = await this.client.request("ui.discuss.request", {
          request_id: makeRequestId("cdisc"),
          target_kind: "project",
          project_id: p.project_id,
          selection_ids: p.selection_ids,
          note: p.note || "",
          expected_preview_digest: p.preview_digest,
        });
      } catch (err) {
        this.notice = `Discuss handoff rejected: ${String(err?.message ?? err)}`;
      }
      innerCx.notify();
    });
  }

  searchKnowledge(cx) {
    const pid = this.client.boundProjectId;
    if (!this.client.isConnected() || !pid) return;
    cx.spawn(async (innerCx) => {
      await this._fetchKnowledge(pid);
      innerCx.notify();
    });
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
      this._needsReload = true;
      this._forceReload = true;
    }
    if (this._connecting || this._refreshInFlight) return;
    if (this.currentProjectId() !== this.client.boundProjectId) {
      this.projects = [];
      this.tasks = [];
      this.knowledge = [];
      this.inventory = null;
      this.selectedTaskIds.clear();
      this.connectAndLoad(cx);
    } else if (!this.client.isConnected()) {
      if (Date.now() >= this._nextReconnectAt) this.connectAndLoad(cx);
    } else if (this._needsReload) {
      if (this._forceReload || (Date.now() - this._lastFetchAt) >= this.minRefreshIntervalMs) {
        this._needsReload = false;
        this._forceReload = false;
        this.reload(cx);
      }
    }
  }

  render() {
    const t = theme();
    const compact = layoutOptions().density === "compact";
    const pad = compact ? 8 : 12;
    const pid = this.currentProjectId();
    const bound = pid === this.client.boundProjectId;
    const project = bound && this.projects.find(p => (p.id ?? p.project_id) === pid);
    const readOnly = !this.client.isConnected();
    const status = this.client.isConnected() && (!this._fresh || this._needsReload || !bound) ? "refreshing" : this.client.status;
    const inFlight = this.client.inFlight();
    const btn = (id, label, action, primary = false, disabled = false) => h_flex().id(id).h(24).px(8).items_center().rounded(5)
      .border_1().border_color(disabled ? t.border : primary ? t.solid : t.input)
      .bg(disabled ? t.surface : primary ? t.solid : t.raised)
      .text_color(disabled ? t.dim : primary ? t.solid_foreground : t.foreground).text_size(11)
      .when(!disabled, el => el.cursor_pointer().hover(s => s.bg(primary ? t.accent : t.hover)).on_click(action))
      .child(label);

    return v_flex().id("maven-companion").track_focus(this.handle).size_full().min_h(0)
      .bg(t.surface).text_color(t.foreground)
      .child(h_flex().h(36).flex_none().px(pad).items_center().justify_between()
        .bg(t.chrome).border_b(1).border_color(t.border)
        .child(div().text_size(12).font_semibold().text_color(t.accent).truncate()
          .child(project ? `COMPANION · ${project.data?.title ?? project.data?.name ?? pid}` : "COMPANION · UNBOUND"))
        .child(h_flex().gap(5)
          .when(readOnly, el => el.child(btn("comp-reconnect", "Reconnect", (_e, cx) => this.reconnectNow(cx), true)))
          .child(btn("comp-refresh", "↻", (_e, cx) => this.reload(cx)))
          .child(btn("comp-hide", "Hide", () => run("layout.hide", { id: "companion" })))))
      .when(Boolean(this.busyAction || inFlight > 0), el => el.child(
        div().px(pad).py(4).bg(t.raised).border_b(1).border_color(t.border).text_size(10.5).text_color(t.working)
          .child(`◐ ${this.busyAction || `${inFlight} request(s) in flight…`}`)
      ))
      .when(Boolean(this.notice || this.client.lastError), el => el.child(
        h_flex().px(pad).py(5).bg(t.raised).border_b(1).border_color(t.border).justify_between().items_center()
          .child(div().flex_1().min_w(0).text_size(11).text_color(t.blocked).child(this.notice || `Last error: ${this.client.lastError}`))
          .when(Boolean(this.notice), xEl => xEl.child(btn("comp-notice-x", "×", (_e, cx) => { this.notice = null; cx.notify(); })))
      ))
      .child(v_flex().id("comp-body").flex_1().min_h(0).p(pad).gap(8).overflow_y_scrollbar().mode("hover").track_scroll(this.scroll)
        .when(!pid, el => el.child(
          v_flex().gap(8).p(10).rounded(7).bg(t.raised).border_1().border_color(t.border)
            .child(div().text_size(12).font_semibold().text_color(t.foreground).child("No project bound to this space"))
            .child(div().text_size(11.5).text_color(t.dim)
              .child("Project context is never guessed from the space title. Bind an explicit project ID below or hide this panel."))
            .when(this.projects.length === 0, n => n.child(
              div().text_size(11).text_color(t.muted).child(`Runtime status: ${this.client.status}`)
            ))
            .children(this.projects.map(p => {
              const id = String(p.id ?? p.project_id ?? "");
              const label = String(p.data?.title ?? p.data?.name ?? p.name ?? id);
              return btn(`bind-${id}`, `Bind ${label}`, (_e, cx) => this.bindCurrentSpace(id, cx), true);
            }))
        ))
        .when(Boolean(pid) && bound, el => el
          .child(h_flex().justify_between().items_center()
            .child(div().text_size(11).text_color(t.dim).truncate().child(`${status} · ${pid.slice(0, 12)} · owner_proof=false`))
            .child(btn("comp-unbind", "Unbind", (_e, cx) => this.bindCurrentSpace(null, cx))))
          .child(h_flex().gap(5)
            .child(btn("comp-tab-tasks", `Tasks (${this.tasks.length})`, (_e, cx) => this.setSection("tasks", cx), this.section === "tasks"))
            .child(btn("comp-tab-know", "Knowledge", (_e, cx) => this.setSection("knowledge", cx), this.section === "knowledge"))
            .child(btn("comp-tab-inv", "Inventory", (_e, cx) => this.setSection("inventory", cx), this.section === "inventory")))
          .when(Boolean(this.discussPreview || this.discussHandoff), elD => elD.child(
            v_flex().p(8).gap(5).rounded(6).bg(t.raised).border_1().border_color(t.accent)
              .child(div().text_size(11).font_semibold().text_color(t.accent).child(
                this.discussHandoff ? `HANDOFF ${this.discussHandoff.handoff_id}` : "PROJECT DISCUSS PREVIEW (READ-ONLY)"
              ))
              .when(Boolean(this.discussPreview), pEl => pEl.child(
                div().text_size(11).text_color(t.foreground).child(
                  `${this.discussPreview.loaded_count} item(s) · digest ${String(this.discussPreview.preview_digest || "").slice(0, 12)}`
                )
              ))
              .child(h_flex().gap(5).justify_end()
                .child(btn("comp-disc-clear", "Clear", (_e, cx) => { this.discussPreview = null; this.discussHandoff = null; cx.notify(); }))
                .when(Boolean(this.discussPreview) && !this.discussHandoff, cEl => cEl.child(
                  btn("comp-disc-ok", "Stage handoff", (_e, cx) => this.confirmProjectDiscuss(cx), true, readOnly)
                )))
          ))
          .when(this.section === "tasks", elT => elT
            .when(Boolean(this.newTaskInput), elAdd => elAdd.child(
              h_flex().gap(5).items_center()
                .child(Input.new(this.newTaskInput).h(26).flex_1().px(7).rounded(5).border_1().border_color(t.input).bg(t.background).text_size(11.5).text_color(t.foreground))
                .child(btn("comp-add-task", "+ Add", (_e, cx) => this.quickAddTask(cx), true, readOnly || !String(this.newTaskTitle || "").trim()))
            ))
            .when(this.selectedTaskIds.size > 0, elSel => elSel.child(
              h_flex().justify_between().items_center()
                .child(div().text_size(11).text_color(t.accent).child(`${this.selectedTaskIds.size} selected`))
                .child(btn("comp-disc-prev", "Discuss in Project", (_e, cx) => this.previewProjectDiscuss(cx), true, readOnly))
            ))
            .child(div().text_size(11).font_semibold().text_color(t.muted).child(`TASKS (${this.tasks.length})`))
            .when(this.tasks.length === 0, n => n.child(
              div().text_size(12).text_color(t.dim).child("No tasks in bound project.")
            ))
            .children(this.tasks.slice((this.tasksPage - 1) * this.tasksPageSize, this.tasksPage * this.tasksPageSize).map(rec => {
              const labels = { open: "Not started", in_progress: "In progress", blocked: "Blocked", completed: "Completed", cancelled: "Dropped" };
              const st = String(rec.state ?? rec.data?.state ?? "open");
              const prio = typeof rec.data?.priority === "number" ? `P${rec.data.priority}` : "P3";
              const selected = this.selectedTaskIds.has(rec.id);
              const due = rec.data?.due ? ` · due ${rec.data.due}` : "";
              return v_flex().id(`ctask-${rec.id}`).px(8).py(5).gap(3).rounded(6)
                .bg(selected ? t.selected : t.raised).border_1().border_color(selected ? t.accent : t.border)
                .cursor_pointer().on_click((_e, cx) => this.toggleSelectTask(rec.id, cx))
                .child(h_flex().gap(6).items_center()
                  .child(div().text_size(11).font_semibold().text_color(t.accent).child(prio))
                  .child(div().flex_1().min_w(0).truncate().text_size(12).text_color(t.foreground).child(`${rec.data?.title ?? rec.id}${due}`))
                  .child(btn(`cfoc-${rec.id}`, "★", (_e, cx) => { cx.stop_propagation(); this.pinTaskToFocus(rec, cx); }, false, readOnly))
                  .child(btn(`cstate-${rec.id}`, labels[st] ?? st, (_e, cx) => { cx.stop_propagation(); this.cycleTaskState(rec, cx); }, false, readOnly)));
            }))
            .when(this.tasks.length > this.tasksPageSize, elPg => elPg.child(
              h_flex().justify_between().items_center().pt(4).border_t(1).border_color(t.border)
                .child(div().text_size(10.5).text_color(t.dim).child(
                  `Page ${this.tasksPage} of ${Math.ceil(this.tasks.length / this.tasksPageSize)} (${this.tasks.length})`
                ))
                .child(h_flex().gap(4)
                  .child(btn("comp-tpg-prev", "←", (_e, cx) => { this.tasksPage = Math.max(1, this.tasksPage - 1); cx.notify(); }, false, this.tasksPage <= 1))
                  .child(btn("comp-tpg-next", "→", (_e, cx) => { this.tasksPage = Math.min(Math.ceil(this.tasks.length / this.tasksPageSize), this.tasksPage + 1); cx.notify(); }, false, this.tasksPage >= Math.ceil(this.tasks.length / this.tasksPageSize))))
            ))
          )
          .when(this.section === "knowledge", elK => elK
            .when(Boolean(this.knowledgeSearchInput), sEl => sEl.child(
              h_flex().gap(5).items_center()
                .child(Input.new(this.knowledgeSearchInput).h(26).flex_1().px(7).rounded(5).border_1().border_color(t.input).bg(t.background).text_size(11.5).text_color(t.foreground))
                .child(btn("comp-ksearch", "Search", (_e, cx) => this.searchKnowledge(cx), true, readOnly))
            ))
            .when(this.knowledge.length === 0, n => n.child(
              div().text_size(11.5).text_color(t.dim).child("No knowledge records found in bound project.")
            ))
            .children(this.knowledge.slice(0, 12).map((k, i) =>
              v_flex().id(`cknow-${k.id ?? i}`).p(7).gap(2).rounded(6).bg(t.raised).border_1().border_color(t.border)
                .child(div().text_size(11.5).font_medium().text_color(t.foreground).truncate().child(String(k.data?.title ?? k.id)))
                .when(Boolean(k.data?.body), bEl => bEl.child(div().text_size(11).text_color(t.dim).truncate().child(String(k.data.body))))
            ))
          )
          .when(this.section === "inventory", elI => elI
            .when(!this.inventory, n => n.child(
              div().text_size(11.5).text_color(t.dim).child("Loading project inventory…")
            ))
            .when(Boolean(this.inventory), invEl => invEl
              .child(div().text_size(11.5).text_color(t.foreground).child(
                `${this.inventory.folderless ? "Folderless" : "Directory-bound"} · coverage: ${this.inventory.coverage?.status ?? "unknown"} · ${(this.inventory.assets || []).length} asset(s) · ${this.inventory.health?.total_issues ?? 0} issue(s)`
              ))
              .children((this.inventory.assets || []).slice(0, 10).map((a, i) =>
                h_flex().id(`cinv-${a.asset_id ?? i}`).min_h(26).px(7).gap(6).items_center().rounded(5).bg(t.raised)
                  .child(div().flex_1().min_w(0).truncate().text_size(11.5).text_color(t.foreground).child(String(a.name ?? a.asset_id)))
                  .child(div().text_size(10.5).text_color(a.protection_status === "unprotected" ? t.blocked : t.done).child(String(a.protection_status ?? "unknown").replace(/_/g, " ")))
              ))
            )
          )
        ));
  }
}
