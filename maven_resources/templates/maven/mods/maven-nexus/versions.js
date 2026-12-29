// Read-only observations. An installed file, shared host or matching path is not a loaded client.
import { div } from "gpui-kit";
import { h_flex, v_flex } from "gpui-base";
import { pillButton, projectName, statusBadge, textSize } from "./views.js";

export async function loadVersions(ctx, force = false) {
  if (ctx.fixedProject || !ctx.client.isConnected()) return;
  const session = ctx.client.sessionId;
  const prior = ctx.versions;
  if (prior?.session === session && (prior.pending || (!force && Date.now() - prior.at < 60000))) return;
  const view = ctx.versions = { session, pending: true, at: Date.now() };
  try {
    const report = await ctx.client.request("ui.versions", {});
    if (!Array.isArray(report?.machines) || !report.machines.length) throw new Error();
    view.report = report;
  } catch {
    view.error = "Version inventory unavailable. Check the connection and refresh.";
  } finally {
    view.pending = false;
  }
}

export function refreshVersions(ctx, cx) {
  cx.spawn(async inner => {
    const loading = loadVersions(ctx, true);
    inner.notify();
    await loading;
    ctx.notifyViewport(inner);
  });
}

const attention = new Set(["stale", "drift", "missing", "outdated", "path_mismatch", "different_profile"]);
function badge(t, state) {
  const style = state === "current" || state === "online" ? "verified" :
    attention.has(state) || state === "offline" ? "held" : "stopped";
  return statusBadge(t, style, String(state || "unverified").replace(/_/g, " "));
}
function line(t, text, color = t.muted) {
  return div().text_size(textSize(11.5)).text_color(color).child(text);
}
function panel(t, m) {
  return v_flex().min_w(0).p(m.pad).gap(7).rounded(8).bg(t.surface).border_1().border_color(t.border);
}
function project(ctx, id) {
  if (!ctx.showArchived && ctx.archivedIds?.has(id)) return "Archived project";
  return id ? projectName(ctx, id) : "No verified project";
}
function visible(ctx, row) {
  return ctx.showArchived || !ctx.archivedIds?.has(row.project_id);
}
function version(item) {
  return [item.version, item.digest?.slice(0, 10)].filter(Boolean).join(" · ") || "Unknown";
}
function runtime(host) {
  const installed = host.installed_build;
  return !installed || !host.build_id || installed === "source" ? "unverified" :
    installed !== host.build_id ? "stale" : "current";
}
function sessionLabel(row) {
  return [row.terminal || (row.activity === "shared_omp_host" ? "Shared OMP host" : "PID " + (row.pid ?? "?")),
    row.harness.toUpperCase(), String(row.activity || "unknown").replace(/_/g, " ")].join(" · ");
}
function statusOf(item) {
  if (item.skills?.some(x => attention.has(x.status)) || item.mcp?.some(x => attention.has(x.status))) return "stale";
  return item.status || "unverified";
}
function skillsForView(ctx, host) {
  const known = new Set(host.skills.map(s => s.name));
  const rows = [...host.skills];
  for (const row of host.projects) {
    if (!visible(ctx, row)) continue;
    for (const { name } of row.skills) {
      if (known.has(name)) continue;
      known.add(name);
      rows.push({ name, status: "project_only" });
    }
  }
  return rows;
}
function installed(host, projectRow) {
  if (!projectRow?.skills?.length) return host.skills;
  const byName = new Map(host.skills.map(row => [row.name, row]));
  for (const row of projectRow.skills) byName.set(row.name, row);
  return [...byName.values()];
}
function skillLine(t, skill, observed) {
  return v_flex().gap(2).py(4)
    .child(h_flex().items_center().gap(6)
      .child(div().flex_1().min_w(0).text_size(textSize(12)).text_color(t.foreground).child(skill.name))
      .child(badge(t, observed?.status ?? skill.status)))
    .child(line(t, `Installed: ${version(skill)}${observed ? `   ·   Session: ${version(observed)}` : ""}`));
}
function details(ctx, t, m, detail) {
  const { host, section, item, checked } = detail.record;
  let box = v_flex().gap(7).min_w(0).child(line(t, `${host.name} · ${checked}`));
  if (section === "skills") {
    const local = item.status === "project_only";
    box = box.child(local ? line(t, `${item.name} · Project-specific versions`, t.foreground) : skillLine(t, item));
    for (const row of host.projects) {
      if (!visible(ctx, row)) continue;
      const override = row.skills.find(s => s.name === item.name);
      if (local && !override) continue;
      box = box.child(line(t, `${project(ctx, row.project_id)} · ${row.harness.toUpperCase()} · ${override ? `${version(override)} (${override.status})` : "machine default"}`));
    }
    for (const row of host.sessions) {
      if (row.harness === "mcp" || !visible(ctx, row)) continue;
      const seen = row.skills.find(s => s.name === item.name);
      box = box.child(line(t, `${sessionLabel(row)} · ${project(ctx, row.project_id)} · ${seen ? `${version(seen)} (${seen.status})` : "not observed"}`));
    }
    if (attention.has(item.status)) box = box.child(line(t, "Check managed skill files and discovery links before updating this machine.", t.blocked));
    return box;
  }
  const isSession = section === "sessions";
  const config = isSession ? host.projects.find(r => r.project_id === item.project_id && r.harness === item.harness) : item;
  box = box.child(line(t, `${project(ctx, item.project_id)} · ${item.harness.toUpperCase()}`, t.foreground));
  if (isSession) {
    box = box.child(line(t, `${sessionLabel(item)} · ${item.terminal ? `PID ${item.pid ?? "?"}` : host.name}`, t.foreground))
      .child(line(t, `Active session build: ${item.build_id || "not observed"}`));
  }
  if (config) box = box.child(line(t, `Configured MCP: ${config.version || "unknown"} · ${config.build_id || "unknown build"} · ${config.status}`));
  const processes = isSession ? item.mcp.filter(p => visible(ctx, p)) :
    host.sessions.flatMap(s => s.mcp.filter(p => p.project_id === item.project_id).map(p => ({ ...p, source: sessionLabel(s) })));
  if (!processes.length) box = box.child(line(t, "No directly observed MAVEN MCP. A shared server is not proof of a client connection."));
  for (const proc of processes) {
    box = box.child(line(t, `${proc.source || project(ctx, proc.project_id)} · MCP PID ${proc.pid} · ${proc.version || "unknown"} · ${proc.build_id || "unknown build"} · ${proc.status}`, t.foreground));
  }
  if (attention.has(statusOf(item)) || processes.some(p => attention.has(p.status))) {
    box = box.child(line(t, isSession ? "Save work first. Reload skills or reconnect MAVEN from the idle client. Restart the harness for changed hooks." : "Check this project's MCP configuration and skill links against the installed build before reconnecting.", t.blocked));
  }
  if (item.harness === "mcp") return box.child(line(t, "Shared or detached process. Reconnect only from its original client, never from the background host."));
  const skills = installed(host, config);
  box = box.child(line(t, isSession ? "Skills · Registered means discovered, not necessarily read. No observation is not proof of absence." : "Effective skill files · Includes project overrides. Open Sessions for in-memory evidence."));
  for (const skill of skills) {
    const observed = isSession ? item.skills.find(s => s.name === skill.name) || { status: "unverified" } : null;
    box = box.child(skillLine(t, skill, observed));
  }
  if (isSession) for (const seen of item.skills) {
    if (!skills.some(s => s.name === seen.name)) box = box.child(skillLine(t, { name: seen.name }, seen));
  }
  return box;
}

function renderHost(ctx, t, m, host, checked) {
  let box = panel(t, m).child(h_flex().items_center().gap(6)
    .child(div().flex_1().min_w(0).text_size(textSize(m.head)).font_semibold().text_color(t.foreground).child(host.name))
    .child(badge(t, host.state === "online" ? runtime(host) : host.state)));
  if (host.state !== "online") {
    const reason = host.state === "offline" ? "Reconnect the machine in Herdr, then refresh." :
      host.state === "no_route" ? "No enrolled outbound Herdr route from this machine." : "Check the remote service and its version reporting support.";
    return box.child(line(t, `No live version data. ${reason}`));
  }
  const packages = (core, priv) => `MAVEN ${core || "unknown"} · Private ${priv || "not reported"}`;
  box = box.child(line(t, `Installed: ${packages(host.installed_version, host.installed_private_version)}`))
    .child(line(t, `Running: ${packages(host.version, host.private_version)} · ${host.mode || "unknown mode"}`, t.foreground))
    .child(line(t, `Service build: ${host.build_id || "unverified"}`));
  if (host.installed_build !== host.build_id) box = box.child(line(t, `On disk: ${host.installed_build || "unknown"}`, t.blocked));
  if (host.mode === "fast-dev") box = box.child(line(t, "Fast rollout · local changes, not a published release."));
  for (const issue of host.issues) box = box.child(line(t, issue, t.blocked));
  const sections = { sessions: "Sessions", projects: "Project setups", skills: "Skills" };
  const section = ctx.versionSections?.get(host.device_id) || "sessions";
  const rows = section === "skills" ? skillsForView(ctx, host) : host[section].filter(row => visible(ctx, row));
  let stale = 0, unknown = 0;
  for (const row of rows) {
    const status = statusOf(row);
    if (attention.has(status)) stale++;
    else if (status === "unverified") unknown++;
  }
  box = box.child(h_flex().gap(5).flex_wrap().children(Object.entries(sections).map(([key, label]) =>
    pillButton(t, `ver-${host.device_id}-${key}`, label, (_e, cx) => {
      if (!ctx.versionSections) ctx.versionSections = new Map();
      ctx.versionSections.set(host.device_id, key);
      cx.notify();
    }, { primary: key === section }))));
  if (!rows.length) return box.child(line(t, `No ${sections[section].toLowerCase()} reported.`));
  box = box.child(line(t, `${rows.length} shown · ${stale} need attention · ${unknown} unverified`, stale ? t.blocked : t.muted));
  return box.children(rows.map((item, i) => {
    const shared = item.harness === "mcp";
    const title = section === "skills" ? item.name : section === "projects" ?
      `${project(ctx, item.project_id)} · ${item.harness.toUpperCase()}` : sessionLabel(item);
    const secondary = section === "skills" ? (item.status === "project_only" ?
      host.projects.filter(p => visible(ctx, p) && p.skills.some(s => s.name === item.name))
        .map(p => `${project(ctx, p.project_id)} · ${p.harness.toUpperCase()}`).join(", ") :
      `Machine default · ${version(item)}`) : section === "projects" ?
      `MCP ${item.version || "unknown"} · ${item.build_id || "no verified build"}` : shared ?
      item.mcp.map(p => project(ctx, p.project_id)).join(", ") || "Shared process" :
      `${project(ctx, item.project_id)} · ${item.build_id || "build not observed"}`;
    return v_flex().id(`ver-${host.device_id}-${section}-${i}`).gap(3).px(9).py(7).rounded(6).bg(t.raised)
      .cursor_pointer().hover(s => s.bg(t.hover)).on_click((_e, cx) =>
        ctx.openDetail("version", { host, section, item, checked }, cx, { title, render: details }))
      .child(h_flex().items_center().gap(5)
        .child(div().flex_1().min_w(0).truncate().text_size(textSize(m.text)).font_medium().text_color(t.foreground).child(title))
        .child(badge(t, statusOf(item))))
      .child(line(t, secondary));
  }));
}

export function renderVersionsView(ctx, t, m) {
  const view = ctx.versions;
  const box = v_flex().gap(m.gap + 4).w_full()
    .child(h_flex().items_center().justify_between()
      .child(div().text_size(textSize(m.head)).font_semibold().text_color(t.foreground).child("Versions"))
      .child(pillButton(t, "ver-refresh", "Refresh", (_e, cx) => refreshVersions(ctx, cx), {
        disabled: !ctx.client.isConnected() || Boolean(view?.pending && view.session === ctx.client.sessionId),
      })))
    .child(line(t, "Enrolled machines · Installed files and live session evidence. Unverified means no reliable observation."));
  if (!ctx.client.isConnected()) return box.child(line(t, "Reconnect to check versions."));
  if (view?.error) return box.child(line(t, view.error, t.blocked));
  if (!view || view.session !== ctx.client.sessionId || view.pending) return box.child(line(t, "Checking installed versions and open sessions…"));
  const checked = view.report.checked_at.replace("T", " ").replace("+00:00", " UTC");
  return box.child(line(t, `Checked ${checked}`)).children(view.report.machines.map(host => renderHost(ctx, t, m, host, checked)));
}
