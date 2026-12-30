// Only read projections here. Mutations use the existing, explicit workspace actions.
export function isCurrent(ctx, detail) {
  return detail === ctx.detail && ctx.client.isConnected() && detail.session === ctx.client.sessionId &&
    detail.activity === ctx.currentActivity() && (detail.project === undefined || detail.project === ctx.selectedProjectId) &&
    (detail.kind !== "inbox" || ctx.inbox === detail.extra.inbox);
}

export function inboxTargets(ctx, detail) {
  const box = ctx.inbox;
  if (!box.meta || box.loading || box.error || box.busy || ctx.fixedProject ||
      ctx.currentActivity() !== "inbox" || !ctx.client.isConnected()) return [];
  if (detail) {
    if (!isCurrent(ctx, detail) || detail.kind !== "inbox" || detail.pending || detail.error || !detail.messages ||
        detail.record.withheld) return [];
    return [detail.record];
  }
  if (ctx.detail || box.choosing || box.settings) return [];
  return box.rows.filter(row => box.checked.get(row.key) === row.row_revision);
}

export async function loadDetail(ctx, detail) {
  const { kind, record } = detail;
  const read = (op, args) => ctx.client.request(op, args);
  if (kind === "inbox") {
    const { source, key, row_revision } = record;
    const { row, messages } = await read("inbox.get", { source, key, row_revision });
    if (row.source !== source || row.key !== key || row.row_revision !== row_revision ||
        !Array.isArray(messages)) throw new Error("Conversation changed");
    detail.record = row;
    detail.messages = messages;
  } else if (kind === "machine") {
    detail.health = await read("machine.health", { device_id: record.device_id });
    if (detail.health.device_id !== record.device_id) throw new Error("Device changed");
  } else if (kind === "change" && ["task", "knowledge", "project", "focus", "workspace"].includes(record.kind)) {
    // The activity log identifies the document, not a historical revision.
    const { record: current } = await read(`${record.kind}.get`, { project_id: record.project_id, id: record.id });
    if (!current || current.project_id !== record.project_id || current.id !== record.id || current.kind !== record.kind) {
      throw new Error("Record no longer visible");
    }
    detail.current = current;
  }
}
