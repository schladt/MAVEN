// Discuss with…: one popover to choose who discusses the exact chosen records, and where each request stands.
// The service owns the queue, the wake and the receipt. Nothing here types into a terminal.
import { div } from "gpui-kit";
import { h_flex, v_flex, Input, InputState, Popover, Scrollbar, ScrollHandle } from "gpui-base";
import { agents, panes, run } from "herdr";
import { makeUuidV4 } from "./protocol.js";
import { pillButton, statusBadge, textSize } from "./views.js";

const HARNESS = { omp: "OMP", agy: "Antigravity" };
const ACTIVITY = { idle: "Idle", done: "Idle", working: "Working", blocked: "Needs your answer", draft: "Unsent draft" };
const GROUPS = [["project", "This project"], ["nexus", "Nexus portfolio"], ["other", "Can’t receive this"]];
const STATES = { waiting: ["connecting", "WAITING"], notified: ["connecting", "SENT"], delivered: ["verified", "DELIVERED"] };

const pin = r => ({ project_id: r.project_id, kind: r.kind, id: r.id, revision: r.revision });

// Details act on the open record only, never on rows checked behind it.
export function detailItems(detail) {
  if (detail.pending || detail.error) return [];
  const r = detail.current || detail.record;
  if (!r.revision || !r.project_id) return [];
  if (detail.kind === "asset") return [pin({ ...r, kind: "inventory.asset", id: r.asset_id })];
  return r.id ? [pin({ ...r, kind: r.kind || detail.kind })] : [];
}

export const taskItems = tasks => [...tasks.values()].map(r => pin({ ...r, kind: "task" }));

export function closeDiscuss(ctx, cx) {
  const box = ctx.discuss;
  if (!box) return;
  ctx.discuss = null;
  box.input.release?.();
  box.scroll.release?.();
  cx?.notify();
}

export function openDiscuss(ctx, key, items, cx) {
  closeDiscuss(ctx);
  if (!items.length || !ctx.client.isConnected()) return;
  const box = ctx.discuss = { key, items, input: InputState.new({ placeholder: "Search sessions" }), scroll: ScrollHandle.new(),
    session: ctx.client.sessionId, sessions: [], machines: [], checking: new Set(), start: null, showAll: false, busy: false, error: "" };
  box.input.on("change", (_e, inner) => inner.notify());
  box.input.focus?.();
  load(ctx, box, null, cx);
  cx.notify();
}

const isOpen = (ctx, box) => ctx.discuss === box && box.session === ctx.client.sessionId;
const scope = ctx => ctx.fixedProject ? { project_id: ctx.fixedProject } : {};

// This machine answers first. Each connected machine then fills in on its own.
function load(ctx, box, machine, cx) {
  const name = machine?.name || "This machine";
  box.checking.add(name);
  cx.spawn(async inner => {
    try {
      const result = await ctx.client.request("discussion.sessions", { ...scope(ctx),
        projects: [...new Set(box.items.map(i => i.project_id))], ...(machine ? { device_id: machine.device_id } : {}) });
      if (!isOpen(ctx, box)) return;
      box.sessions.push(...result.sessions.map(s => ({ ...s, machine: machine?.name || "" })));
      if (!machine) {
        box.machines = result.machines;
        box.start = result.start;
        for (const m of result.machines) if (m.state === "connected") load(ctx, box, m, inner);
      }
    } catch (err) {
      if (!isOpen(ctx, box)) return;
      if (machine) machine.state = "unavailable";
      else box.error = `Sessions unavailable: ${String(err?.message ?? err)}`;
    } finally {
      box.checking.delete(name);
      if (isOpen(ctx, box)) inner.notify();
    }
  });
}

// Prefer the names people see in Herdr. The session ID, never a name, decides the recipient.
function described(row) {
  const agent = agents().find(a => a.address === row.address);
  const title = agent?.pane_name || agent?.tab_name || row.name || agent?.title || "";
  const harness = HARNESS[row.harness] || row.harness;
  return { ...row, title: title || `${harness} session`, place: agent?.space_name || "",
    facts: [harness, row.project || "No project", row.machine || "This machine", ACTIVITY[row.activity] || "Status unknown"] };
}

export function visibleSessions(box) {
  const words = String(box.input.value?.() || "").trim().toLowerCase().split(/\s+/).filter(Boolean);
  return box.sessions.map(described).filter(row => {
    const text = [row.title, row.name, row.place, row.address, ...row.facts].join(" ").toLowerCase();
    return words.every(word => text.includes(word));
  });
}

export function focusTerminal(address) {
  if (agents().some(a => a.address === address)) run("agent.focus", { terminal: address });
  else if (panes().some(p => p.terminal === address)) run("pane.focus", { terminal: address });
  // A tab here cannot hold another machine's terminal, so show it in the focused pane instead.
  else if (address.includes("/")) run("terminal.show", { terminal: address });
  else run("terminal.keep", { terminal: address, place: "tab" });
}

export function beginDiscuss(ctx, body, cx) {
  const box = ctx.discuss;
  if (!box || box.busy) return;
  // A lost reply is retried with the same request, so it can never reach a second session.
  const request = JSON.stringify(body);
  if (box.request !== request) Object.assign(box, { request, id: makeUuidV4() });
  box.busy = true;
  box.error = "";
  cx.notify();
  cx.spawn(async inner => {
    try {
      const item = await ctx.client.request("discussion.start", { id: box.id, items: box.items, ...scope(ctx), ...body });
      ctx.discussions = [item, ...ctx.discussions.filter(d => d.id !== item.id)];
      ctx.discussPollAt = Date.now() + 1000;
      if (item.address) focusTerminal(item.address);
      else ctx.discussFocus = item.id;
      if (ctx.discuss === box) closeDiscuss(ctx);
    } catch (err) {
      box.error = String(err?.message ?? err);
    } finally {
      box.busy = false;
      ctx.notifyViewport(inner);
    }
  });
}

export function cancelDiscuss(ctx, item, cx) {
  cx.spawn(async inner => {
    try {
      const saved = await ctx.client.request("discussion.cancel", { id: item.id, ...scope(ctx) });
      ctx.discussions = ctx.discussions.map(d => d.id === saved.id ? saved : d);
    } catch (err) {
      ctx.statusNotice = String(err?.message ?? err);
    }
    ctx.notifyViewport(inner);
  });
}

export function pollDiscussions(ctx, cx) {
  ctx.discussPollAt = Infinity;
  const session = ctx.client.sessionId;
  cx.spawn(async inner => {
    let active = false;
    try {
      const { items } = await ctx.client.request("discussion.status", scope(ctx));
      if (session !== ctx.client.sessionId) return;
      const changed = JSON.stringify(items) !== JSON.stringify(ctx.discussions);
      ctx.discussions = items;
      active = items.some(d => d.active);
      const started = items.find(d => d.id === ctx.discussFocus);
      if (started?.address) {
        ctx.discussFocus = null;
        focusTerminal(started.address);
      }
      if (changed) ctx.notifyViewport(inner);
    } catch {
      // Keep the last known state. The service continues without this view.
    } finally {
      ctx.discussPollAt = Date.now() + (active ? 1500 : 20000);
    }
  });
}

function sessionRow(ctx, t, row, index) {
  const off = Boolean(row.disabled);
  return v_flex().id(`discuss-session-${index}`).flex_none().px(8).py(5).gap(1).rounded(6).bg(off ? t.surface : t.raised)
    .when(!off, el => el.cursor_pointer().hover(s => s.bg(t.hover)).on_click((_e, cx) => beginDiscuss(ctx, { session: {
      device_id: row.device_id, harness: row.harness, session_id: row.session_id, address: row.address, name: row.title } }, cx)))
    .child(div().truncate().text_size(textSize(12)).font_medium().text_color(off ? t.dim : t.foreground).child(row.title))
    .child(div().truncate().text_size(textSize(11)).text_color(t.muted).child(
      [...row.facts, row.place && `${row.place} space`].filter(Boolean).join(" · ")))
    .when(off, el => el.child(div().text_size(textSize(11)).text_color(t.blocked).child(row.disabled)));
}

function popover(ctx, t, box) {
  const width = Math.max(220, Math.min(420, (ctx.panelWidth || 440) - 24));
  const found = visibleSessions(box);
  const hidden = found.filter(r => r.group === "other").length;
  const shown = GROUPS.filter(([group]) => group !== "other" || box.showAll)
    .map(([group, label]) => [label, found.filter(r => r.group === group)]).filter(([, rows]) => rows.length);
  const lines = textSize(shown.reduce((n, [, rows]) => n + 24 + rows.reduce((h, r) => h + (r.disabled ? 70 : 53), 0), 0));
  const small = (text, color = t.muted) => div().flex_none().text_size(textSize(11)).text_color(color).child(text);
  const away = box.machines.filter(m => m.state !== "connected")
    .map(m => `${m.name}: ${m.state === "offline" ? "offline" : m.state === "not_linked" ? "MAVEN is not linked" : "did not answer"}`);
  const count = box.items.length;
  let index = 0;
  return v_flex().id("discuss-popover").w(width).max_h(Math.max(260, (ctx.panelHeight || 640) - 60)).p(10).gap(7).rounded(8)
    .bg(t.surface).border_1().border_color(t.accent).text_color(t.foreground)
    .on_mouse_down("left", (_e, cx) => cx.stop_propagation())
    .child(div().flex_none().text_size(textSize(12.5)).font_semibold().child(`Discuss ${count} ${count === 1 ? "item" : "items"} with…`))
    .child(Input.new(box.input).flex_none().h(textSize(28)).px(8).rounded(5).border_1().border_color(t.input).bg(t.background)
      .text_size(textSize(12)).text_color(t.foreground))
    .when(Boolean(box.error), el => el.child(small(box.error, t.blocked)))
    .when(shown.length > 0, el => el.child(div().flex_none().relative().h(Math.max(60, Math.min(lines, (ctx.panelHeight || 640) - 320)))
      .child(v_flex().id("discuss-sessions").absolute().inset_0().gap(3).overflow_y_scroll().track_scroll(box.scroll)
        .children(shown.flatMap(([label, rows]) => [small(label, t.accent), ...rows.map(row => sessionRow(ctx, t, row, index++))])))
      .child(Scrollbar.vertical("discuss-sessions").absolute().inset_0())))
    .when(!shown.length && !box.checking.size && !box.error, el => el.child(small(
      box.input.value?.() ? "No matching sessions." : "No open session can receive this. Start one below.")))
    .when(box.checking.size > 0, el => el.child(small(`Checking ${[...box.checking].join(", ")}…`)))
    .when(away.length > 0, el => el.child(small(away.join(" · "))))
    .when(hidden > 0, el => el.child(h_flex().flex_none().child(pillButton(t, "discuss-show-all",
      box.showAll ? "Hide others" : `Show all (${hidden} more)`, (_e, cx) => { box.showAll = !box.showAll; cx.notify(); }))))
    .when(Boolean(box.start), el => el.child(startNew(ctx, t, box, small)));
}

function startNew(ctx, t, box, small) {
  const { start } = box;
  const names = { omp: "OMP", agy: "Antigravity" };
  return v_flex().flex_none().gap(4).pt(6).border_t(1).border_color(t.border)
    .child(small("Start new project session", t.accent))
    .when(Boolean(start.reason), el => el.child(small(start.reason)))
    .children(start.folders.map((folder, i) => v_flex().gap(4)
      .child(div().truncate().tooltip(folder.path).text_size(textSize(11)).text_color(t.muted).child(`${start.title} · ${folder.path}`))
      .child(h_flex().gap(6).flex_wrap().children(Object.keys(names).map(h => pillButton(t, `discuss-new-${h}-${i}`, `New ${names[h]}`,
        (_e, cx) => beginDiscuss(ctx, { new: { folder: folder.id, harness: h } }, cx), {
          disabled: box.busy || !start.harnesses.includes(h),
          hint: start.harnesses.includes(h) ? "Opens in its own tab. The project leader is not changed." : `${names[h]} is not installed here`,
        }))))));
}

export function discussButton(ctx, t, key, items) {
  const open = ctx.discuss?.key === key;
  const disabled = !items.length || !ctx.client.isConnected() || ctx.client.scope === "ui.read";
  if (disabled) return pillButton(t, `${key}-discuss`, "Discuss with…", null, { disabled });
  return Popover.new(`${key}-discuss-popover`).open(open)
    .on_open_change((next, cx) => next ? openDiscuss(ctx, key, items, cx) : closeDiscuss(ctx, cx))
    .trigger(pillButton(t, `${key}-discuss`, "Discuss with…", null, { primary: open }))
    .when(open, el => el.content(popover(ctx, t, ctx.discuss)));
}

export function renderDiscussions(ctx, t, m) {
  const items = ctx.discussions.filter(d => d.reason !== "cancelled" && !ctx.discussHidden.has(d.id));
  if (!items.length) return null;
  return v_flex().flex_none().gap(5).children(items.slice(0, 5).map(item => {
    const [badge, label] = STATES[item.state] || ["failed", "NOT DELIVERED"];
    const unsure = item.reason === "unconfirmed";
    const what = `${item.count} ${item.tasks ? (item.count === 1 ? "task" : "tasks") : (item.count === 1 ? "item" : "items")}`;
    return v_flex().id(`discussion-${item.id}`).px(m.pad).py(6).gap(4).rounded(8).bg(t.surface).border_1()
      .border_color(item.state === "stopped" ? t.blocked : t.border)
      .child(h_flex().gap(6).items_center().flex_wrap()
        .child(statusBadge(t, unsure ? "held" : badge, unsure ? "NOT CONFIRMED" : label))
        .child(div().min_w(0).text_size(textSize(12)).text_color(t.foreground).child(
          `${what} · ${item.name || HARNESS[item.harness]}${item.machine ? ` on ${item.machine}` : ""}`)))
      .when(item.state !== "delivered", el => el.child(div().text_size(textSize(11)).text_color(t.muted).child(item.detail)))
      .child(h_flex().gap(6).flex_wrap()
        .when(Boolean(item.address), el => el.child(pillButton(t, `discussion-open-${item.id}`, "Open session", () => focusTerminal(item.address))))
        .when(item.can_cancel, el => el.child(pillButton(t, `discussion-cancel-${item.id}`, "Cancel", (_e, cx) => cancelDiscuss(ctx, item, cx))))
        .when(!item.active, el => el.child(pillButton(t, `discussion-hide-${item.id}`, "Dismiss", (_e, cx) => {
          ctx.discussHidden.add(item.id);
          cx.notify();
        }))));
  }));
}
