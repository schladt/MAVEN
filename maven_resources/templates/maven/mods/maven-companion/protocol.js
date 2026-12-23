// Self-contained loopback mutual-secret WebSocket client for maven-companion.
// Uses --scope ui.companion --project <UUID> when bound, --scope ui.read when unbound.
// No custom crypto, no frame MACs, no credentials in URLs/shared/localStorage/logs.

import { randomBytes } from "crypto";
import { exec, home } from "herdr";
import { WebSocket } from "websocket";

export const PROTOCOL_VERSION = "maven-ui/1";

function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length || a.length === 0) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

function validateTicket(ticket) {
  if (!ticket || typeof ticket !== "object") throw new Error("Empty bootstrap ticket");
  if (ticket.protocol !== PROTOCOL_VERSION) throw new Error("Protocol mismatch");
  if (ticket.host !== "127.0.0.1") throw new Error("Non-loopback endpoint rejected");
  if (!Number.isInteger(ticket.port) || ticket.port < 1 || ticket.port > 65535) throw new Error("Invalid endpoint port");
  if (ticket.url !== `ws://127.0.0.1:${ticket.port}/ws`) throw new Error("Invalid WebSocket URL");
  if (typeof ticket.instance_id !== "string" || ticket.instance_id.length < 16) throw new Error("Invalid instance_id");
  if (typeof ticket.ticket_id !== "string" || ticket.ticket_id.length < 16) throw new Error("Invalid ticket_id");
  if (typeof ticket.server_secret !== "string" || ticket.server_secret.length < 32) throw new Error("Invalid server_secret");
  if (typeof ticket.client_secret !== "string" || ticket.client_secret.length < 32) throw new Error("Invalid client_secret");
  if (ticket.owner_proof !== false) throw new Error("Refusing owner_proof claim");
  if (!Number.isInteger(ticket.expires_at) || ticket.expires_at <= Math.floor(Date.now() / 1000)) {
    throw new Error("Ticket expired");
  }
  return ticket;
}

export function resolveRuntimeRoot(propRoot) {
  if (typeof propRoot === "string" && propRoot.trim().startsWith("/")) return propRoot.trim();
  try {
    const saved = localStorage.getItem("maven.root");
    if (saved && saved.trim().startsWith("/")) return saved.trim();
  } catch {}
  return `${home().replace(/\/+$/, "")}/.maven/local`;
}

export function makeRequestId(prefix = "comp") {
  return `${prefix}-${Date.now().toString(36)}-${randomBytes(8).toString("hex")}`;
}

export class CompanionClient {
  constructor(options = {}) {
    this.runtimeRoot = resolveRuntimeRoot(options.runtimeRoot);
    this.helperBin = options.helperBin || "maven";
    this.boundProjectId = options.projectId ?? null;
    this.onState = options.onState || (() => {});
    this.onEvent = options.onEvent || (() => {});

    this.status = "disconnected";
    this.lastError = null;
    this.instanceId = null;
    this.sessionId = null;
    this.sequence = 0;

    this._ws = null;
    this._nextMsgId = 1;
    this._pending = new Map();
    this._closed = false;
    this._connecting = false;
  }

  isConnected() {
    return this.status === "connected" && this._ws !== null;
  }

  _setStatus(status, error = null) {
    this.status = status;
    this.lastError = error;
    this.onState({ status, error, sequence: this.sequence });
  }

  _drop(reason = "Disconnected") {
    const ws = this._ws;
    this._ws = null;
    this.sessionId = null;
    const pending = [...this._pending.values()];
    this._pending.clear();
    for (const p of pending) p.reject(new Error(reason));
    if (ws) ws.close().catch(() => {});
  }

  async rebind(projectId) {
    this.boundProjectId = projectId ?? null;
    this._drop("Project binding changed");
    this._setStatus("disconnected", null);
  }

  async connect() {
    if (this._closed || this._connecting || this.isConnected()) return;
    this._connecting = true;
    this._setStatus("connecting", null);

    let ws = null;
    try {
      const args = ["--root", this.runtimeRoot, "ui-ticket"];
      if (this.boundProjectId) {
        args.push("--scope", "ui.companion", "--project", this.boundProjectId);
      } else {
        args.push("--scope", "ui.read");
      }
      const res = await exec(this.helperBin, args, { timeout: 10000 });
      if (res.code !== 0) throw new Error((res.stderr || res.stdout || "ui-ticket failed").trim());
      const ticket = validateTicket(JSON.parse(res.stdout));
      ws = await WebSocket.connect(ticket.url);

      // Step 1: Send ONLY ticket_id.
      await ws.write(JSON.stringify({
        type: "auth.hello",
        protocol: PROTOCOL_VERSION,
        ticket_id: ticket.ticket_id,
      }));

      // Step 2: Check server_secret + instance_id BEFORE releasing client_secret.
      const rawServer = await ws.read();
      if (typeof rawServer !== "string") throw new Error("Expected text auth.server frame");
      const serverMsg = JSON.parse(rawServer);
      if (serverMsg.type !== "auth.server" || serverMsg.instance_id !== ticket.instance_id) {
        throw new Error(serverMsg.message || "Server instance mismatch");
      }
      if (!constantTimeEqual(serverMsg.server_secret, ticket.server_secret)) {
        throw new Error("Server secret mismatch");
      }

      // Step 3: Release client_secret and await auth.ok.
      await ws.write(JSON.stringify({
        type: "auth.client",
        client_secret: ticket.client_secret,
      }));

      const rawOk = await ws.read();
      if (typeof rawOk !== "string") throw new Error("Expected text auth.ok frame");
      const okMsg = JSON.parse(rawOk);
      if (okMsg.type !== "auth.ok" || okMsg.instance_id !== ticket.instance_id || okMsg.owner_proof !== false) {
        throw new Error(okMsg.message || "Authentication rejected");
      }

      this._ws = ws;
      this.instanceId = ticket.instance_id;
      this.sessionId = okMsg.session_id;
      this.sequence = typeof okMsg.sequence === "number" ? okMsg.sequence : 0;
      this._connecting = false;
      this._setStatus("connected", null);

      this._readLoop(ws);
      await this._rpc({
        type: "subscribe",
        projections: ["projects", "tasks", "health"],
        sequence: this.sequence,
        project_id: this.boundProjectId,
      });
    } catch (err) {
      this._connecting = false;
      if (ws) ws.close().catch(() => {});
      this._drop("Companion connection failed");
      this._setStatus("error", String(err?.message ?? err));
    }
  }

  async _readLoop(ws) {
    try {
      while (!this._closed && this._ws === ws) {
        const raw = await ws.read();
        if (typeof raw !== "string") throw new Error("Unexpected binary frame");
        const msg = JSON.parse(raw);
        if (msg.type === "res") {
          const entry = this._pending.get(msg.id);
          if (entry) {
            this._pending.delete(msg.id);
            if (msg.ok) entry.resolve(msg.result);
            else entry.reject(new Error(msg.error?.message || msg.error?.code || "Rejected"));
          }
        } else if (msg.type === "event") {
          if (typeof msg.sequence === "number") this.sequence = Math.max(this.sequence, msg.sequence);
          this.onEvent(msg);
        }
      }
    } catch (err) {
      if (this._ws === ws) {
        this._drop(String(err?.message ?? err));
        if (!this._closed) this._setStatus("disconnected", String(err?.message ?? err));
      }
    }
  }

  async _rpc(inner) {
    if (!this.isConnected()) throw new Error("Companion not connected");
    const id = `c-${this._nextMsgId++}`;
    const message = { ...inner, id };
    const promise = new Promise((resolve, reject) => {
      this._pending.set(id, { resolve, reject });
    });
    try {
      await this._ws.write(JSON.stringify(message));
    } catch (err) {
      this._pending.delete(id);
      throw err;
    }
    return promise;
  }

  async request(op, args = {}) {
    return this._rpc({ type: "req", op, args });
  }

  async close() {
    this._closed = true;
    this._drop("Companion closed");
  }
}
