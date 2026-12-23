// Lightweight collapsible MAVEN project companion mod (HL-02).
// Explicitly bound to a verified project_id (NEVER guessed from Herdr space title).
// Hiding returns the space to normal terminal use without disturbing terminals.

import { View, div } from "gpui-kit";
import { h_flex, v_flex, ScrollHandle } from "gpui-base";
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
    this.notice = null;
    this.reconnectDelayMs = 1500;
    this._nextReconnectAt = 0;
    this.section = "tasks"; // tasks | overview | bind

    this.client = new CompanionClient({
      runtimeRoot: opts.runtimeRoot,
      helperBin: opts.helperBin,
      projectId: this.currentProjectId(),
      onState: () => {
        this._fresh = false;
        this._dirty = true;
      },
      onEvent: (ev) => {
        if (ev.kind === "gap" || ev.kind === "changed") this._needsReload = true;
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

  async close() {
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
    this.section = "tasks";
    this._tick(cx);
    cx.notify();
  }

  connectAndLoad(cx) {
    if (this._connecting) return;
    this._connecting = true;
    this._nextReconnectAt = Date.now() + this.reconnectDelayMs;
    this.reconnectDelayMs = Math.min(this.reconnectDelayMs * 2, 15000);
    cx.spawn(async (innerCx) => {
      try {
        const pid = this.currentProjectId();
        if (pid !== this.client.boundProjectId) await this.client.rebind(pid);
        await this.client.connect();
        if (this.client.isConnected()) {
          this.reconnectDelayMs = 1500;
          this._nextReconnectAt = 0;
          await this._fetchData(innerCx);
        }
      } finally {
        this._connecting = false;
        innerCx.notify();
      }
    });
  }

  async _fetchData(cx) {
    const session = this.client.sessionId;
    const pid = this.client.boundProjectId;
    try {
      const projRes = await this.client.request("project.list", {});
      const taskRes = pid ? await this.client.request("task.list", { project_id: pid }) : null;
      if (session !== this.client.sessionId || pid !== this.currentProjectId()) return;
      this.projects = Array.isArray(projRes?.items) ? projRes.items : [];
      this.tasks = Array.isArray(taskRes?.items) ? taskRes.items : [];
      this._fresh = true;
      this.notice = null;
    } catch (err) {
      if (session !== this.client.sessionId) return;
      this._fresh = false;
      this.notice = String(err?.message ?? err);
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

  _tick(cx) {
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
    }
    if (this._connecting) return;
    if (this.currentProjectId() !== this.client.boundProjectId) {
      this.projects = [];
      this.tasks = [];
      this.connectAndLoad(cx);
    } else if (!this.client.isConnected()) {
      if (Date.now() >= this._nextReconnectAt) this.connectAndLoad(cx);
    } else if (this._needsReload) {
      this._needsReload = false;
      this.reload(cx);
    }
  }

  render() {
    const t = theme();
    const compact = layoutOptions().density === "compact";
    const pad = compact ? 8 : 12;
    const pid = this.currentProjectId();
    const bound = pid === this.client.boundProjectId;
    const project = bound && this.projects.find(p => (p.id ?? p.project_id) === pid);
    const status = this.client.isConnected() && (!this._fresh || this._needsReload || !bound) ? "refreshing" : this.client.status;
    const btn = (id, label, action, primary = false) => h_flex().id(id).h(24).px(8).items_center().rounded(5)
      .border_1().border_color(primary ? t.solid : t.input).bg(primary ? t.solid : t.raised)
      .text_color(primary ? t.solid_foreground : t.foreground).text_size(11).cursor_pointer()
      .hover(s => s.bg(primary ? t.accent : t.hover)).on_click(action).child(label);

    return v_flex().id("maven-companion").track_focus(this.handle).size_full().min_h(0)
      .bg(t.surface).text_color(t.foreground)
      .child(h_flex().h(36).flex_none().px(pad).items_center().justify_between()
        .bg(t.chrome).border_b(1).border_color(t.border)
        .child(div().text_size(12).font_semibold().text_color(t.accent).truncate()
          .child(project ? `COMPANION · ${project.data?.title ?? project.data?.name ?? pid}` : "COMPANION · UNBOUND"))
        .child(h_flex().gap(5)
          .child(btn("comp-refresh", "↻", (_e, cx) => this.reload(cx)))
          .child(btn("comp-hide", "Hide", () => run("layout.hide", { id: "companion" })))))
      .when(Boolean(this.notice), el => el.child(
        div().px(pad).py(5).bg(t.raised).border_b(1).border_color(t.border).text_size(11).text_color(t.blocked).child(this.notice)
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
            .child(div().text_size(11).text_color(t.dim).truncate().child(`${status} · ${pid}`))
            .child(btn("comp-unbind", "Unbind", (_e, cx) => this.bindCurrentSpace(null, cx))))
          .child(div().text_size(11).font_semibold().text_color(t.muted).child(`TASKS (${this.tasks.length})`))
          .when(this.tasks.length === 0, n => n.child(
            div().text_size(12).text_color(t.dim).child("No tasks in bound project.")
          ))
          .children(this.tasks.map(rec => {
            const labels = { open: "Not started", in_progress: "In progress", blocked: "Blocked", completed: "Completed", cancelled: "Dropped" };
            const st = String(rec.state ?? rec.data?.state ?? "open");
            const prio = typeof rec.data?.priority === "number" ? `P${rec.data.priority}` : "P3";
            return h_flex().id(`ctask-${rec.id}`).min_h(30).px(8).gap(8).items_center().rounded(6)
              .bg(t.raised).border_1().border_color(t.border)
              .child(div().text_size(11).font_semibold().text_color(t.accent).child(prio))
              .child(div().flex_1().min_w(0).truncate().text_size(12).text_color(t.foreground).child(String(rec.data?.title ?? rec.id)))
              .child(btn(`cstate-${rec.id}`, labels[st] ?? st, (_e, cx) => this.cycleTaskState(rec, cx)));
          }))
        ));
  }
}
