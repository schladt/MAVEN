// Session-bound loopback WebSocket client with OS helper ui-ticket bootstrap
// and simple mutual-secret endpoint proof (no custom crypto, no frame MACs).
// Zero credentials in URLs, shared state, localStorage, or logs. No per-repaint exec.

import { randomBytes } from "crypto";
import { exec, home } from "herdr";
import { WebSocket } from "websocket";

export const PROTOCOL_VERSION = "maven-ui/1";
const DEFAULT_RPC_TIMEOUT_MS = 25000;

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

export function validateTicket(ticket) {
  if (!ticket || typeof ticket !== "object") throw new Error("Bootstrap ticket is empty");
  if (ticket.protocol !== PROTOCOL_VERSION) {
    throw new Error(`Unsupported UI protocol: ${String(ticket.protocol)}`);
  }
  if (ticket.host !== "127.0.0.1") {
    throw new Error("Refusing non-loopback UI endpoint");
  }
  if (!Number.isInteger(ticket.port) || ticket.port < 1 || ticket.port > 65535) {
    throw new Error("Invalid UI endpoint port");
  }
  if (ticket.url !== `ws://127.0.0.1:${ticket.port}/ws`) {
    throw new Error("Refusing unexpected or parameterized WebSocket URL");
  }
  if (typeof ticket.instance_id !== "string" || ticket.instance_id.length < 16) {
    throw new Error("Invalid runtime instance_id");
  }
  if (typeof ticket.ticket_id !== "string" || ticket.ticket_id.length < 16) {
    throw new Error("Invalid ticket_id");
  }
  if (typeof ticket.server_secret !== "string" || ticket.server_secret.length < 32) {
    throw new Error("Invalid server_secret");
  }
  if (typeof ticket.client_secret !== "string" || ticket.client_secret.length < 32) {
    throw new Error("Invalid client_secret");
  }
  if (ticket.owner_proof !== false) {
    throw new Error("Refusing ticket claiming OS owner proof");
  }
  if (!Number.isInteger(ticket.expires_at) || ticket.expires_at <= Math.floor(Date.now() / 1000)) {
    throw new Error("Bootstrap ticket already expired");
  }
  return ticket;
}

export function resolveRuntimeRoot(propRoot) {
  if (typeof propRoot === "string" && propRoot.trim().startsWith("/")) {
    return propRoot.trim();
  }
  try {
    const saved = localStorage.getItem("maven.root");
    if (saved && saved.trim().startsWith("/")) return saved.trim();
  } catch {}
  return `${home().replace(/\/+$/, "")}/.maven/local`;
}

export function makeRequestId(prefix = "ui") {
  return `${prefix}-${Date.now().toString(36)}-${randomBytes(8).toString("hex")}`;
}

export function makeUuidV4() {
  const bytes = randomBytes(16);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = bytes.toString("hex");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export class MavenClient {
  constructor(options = {}) {
    this.runtimeRoot = resolveRuntimeRoot(options.runtimeRoot);
    this.helperBin = options.helperBin || "maven";
    this.boundProjectId = options.projectId ?? null;
    this.scope = this.boundProjectId !== null ? "ui.project" : options.scope || "ui.read_write";
    this.rpcTimeoutMs = Number.isInteger(options.rpcTimeoutMs) && options.rpcTimeoutMs > 0
      ? options.rpcTimeoutMs
      : DEFAULT_RPC_TIMEOUT_MS;
    this.onState = options.onState || (() => {});
    this.onEvent = options.onEvent || (() => {});

    this.status = "disconnected"; // disconnected | connecting | connected | error
    this.lastError = null;
    this.instanceId = null;
    this.sessionId = null;
    this.sequence = 0;
    this.connectedAt = null;
    this.lastSyncAt = null;
    this.lastLatencyMs = null;
    this.lastFrameBytes = 0;
    this.ticketFetchCount = 0;
    this.reconnectAttempts = 0;

    this._ws = null;
    this._nextMsgId = 1;
    this._pending = new Map();
    this._closed = false;
    this._connecting = false;
  }

  isConnected() {
    return this.status === "connected" && this._ws !== null;
  }

  inFlight() {
    return this._pending.size;
  }

  _emitState() {
    this.onState({
      status: this.status,
      error: this.lastError,
      instanceId: this.instanceId,
      sessionId: this.sessionId,
      sequence: this.sequence,
      inFlight: this._pending.size,
      connectedAt: this.connectedAt,
      lastSyncAt: this.lastSyncAt,
      lastLatencyMs: this.lastLatencyMs,
      lastFrameBytes: this.lastFrameBytes,
      ticketFetchCount: this.ticketFetchCount,
      reconnectAttempts: this.reconnectAttempts,
      ownerProof: false,
    });
  }

  _setStatus(status, error = null) {
    this.status = status;
    this.lastError = error;
    this._emitState();
  }

  _dropConnection(reason = "Disconnected") {
    const ws = this._ws;
    this._ws = null;
    this.sessionId = null;
    // Never replay dropped input: reject all in-flight requests cleanly.
    const pending = [...this._pending.values()];
    this._pending.clear();
    for (const p of pending) {
      p.reject(new Error(reason));
    }
    if (ws) ws.close().catch(() => {});
  }

  // Local, foreground-only owner action. Never send vault metadata through the socket.
  async connectGmail(source, revision) {
    if (!this.isConnected() || this.scope !== "ui.read_write" || this.boundProjectId ||
        !this.helperBin.startsWith("/") || !this.helperBin.endsWith("/maven")) return "unavailable";
    // The WebSocket ticket identifies the UI hub, not the service on the local socket.
    const session = this.sessionId;
    const { instance } = await this.request("system.status", {});
    if (!instance || !this.isConnected() || this.sessionId !== session) return "service";
    const result = await exec(this.helperBin.slice(0, -5) + "python", [
      "-IB", "-m", "maven_nexus.gmail_connect", this.runtimeRoot, instance, source, revision,
    ], { timeout: 300000 });
    return result.code === 0 ? result.stdout.trim() : "helper";
  }

  async fetchTicket() {
    const args = ["--root", this.runtimeRoot, "ui-ticket"];
    if (this.scope === "ui.project" && this.boundProjectId) {
      args.push("--scope", "ui.project", "--project", this.boundProjectId);
    } else if (this.scope && this.scope !== "ui.read_write") {
      args.push("--scope", this.scope);
    }
    const res = await exec(this.helperBin, args, { timeout: 10000 });
    this.ticketFetchCount += 1;
    if (res.code !== 0) {
      throw new Error((res.stderr || res.stdout || "ui-ticket helper failed").trim());
    }
    let parsed;
    try {
      parsed = JSON.parse(res.stdout);
    } catch {
      throw new Error("ui-ticket helper returned invalid JSON");
    }
    return validateTicket(parsed);
  }

  async connect(projections = []) {
    if (this._closed || this._connecting || this.isConnected()) return;
    this._connecting = true;
    this.reconnectAttempts += 1;
    this._setStatus("connecting", null);

    let ws = null;
    try {
      const ticket = await this.fetchTicket();
      ws = await WebSocket.connect(ticket.url);

      // Step 1: Send ONLY ticket_id (do not release client_secret yet).
      await ws.write(JSON.stringify({
        type: "auth.hello",
        protocol: PROTOCOL_VERSION,
        ticket_id: ticket.ticket_id,
      }));

      // Step 2: Verify server proves server_secret + instance_id BEFORE sending client_secret.
      const rawServer = await ws.read();
      if (typeof rawServer !== "string") throw new Error("Expected text auth.server frame");
      const serverMsg = JSON.parse(rawServer);
      if (serverMsg.type === "auth.error") {
        throw new Error(`Auth rejected: ${serverMsg.code || "error"} (${serverMsg.message || ""})`);
      }
      if (serverMsg.type !== "auth.server" || serverMsg.protocol !== PROTOCOL_VERSION) {
        throw new Error("Invalid server auth message");
      }
      if (serverMsg.instance_id !== ticket.instance_id) {
        throw new Error("Endpoint instance mismatch (stale listener)");
      }
      if (!constantTimeEqual(serverMsg.server_secret, ticket.server_secret)) {
        throw new Error("Server secret mismatch (untrusted listener)");
      }

      // Step 3: Release client_secret only after server is verified.
      await ws.write(JSON.stringify({
        type: "auth.client",
        client_secret: ticket.client_secret,
      }));

      const rawOk = await ws.read();
      if (typeof rawOk !== "string") throw new Error("Expected text auth.ok frame");
      const okMsg = JSON.parse(rawOk);
      if (okMsg.type === "auth.error") {
        throw new Error(`Auth rejected: ${okMsg.code || "error"} (${okMsg.message || ""})`);
      }
      if (okMsg.type !== "auth.ok" || okMsg.protocol !== PROTOCOL_VERSION || okMsg.owner_proof !== false ||
          okMsg.scope !== this.scope || okMsg.project_id !== this.boundProjectId) {
        throw new Error("Unexpected authentication confirmation");
      }

      this._ws = ws;
      this.instanceId = ticket.instance_id;
      this.sessionId = okMsg.session_id;
      this.sequence = typeof okMsg.sequence === "number" ? okMsg.sequence : 0;
      this.connectedAt = Date.now();
      this.lastSyncAt = this.connectedAt;
      this.reconnectAttempts = 0;
      this._connecting = false;
      this._setStatus("connected", null);

      this._readLoop(ws);

      if (projections.length) {
        await this.subscribe(projections, this.boundProjectId);
      }
    } catch (err) {
      this._connecting = false;
      if (ws) ws.close().catch(() => {});
      this._dropConnection("Connection failed");
      this._setStatus("error", String(err?.message ?? err));
    }
  }

  async forceReconnect(projections = []) {
    if (this._closed) return;
    this._dropConnection("Manual reconnect");
    this._connecting = false;
    this._setStatus("disconnected", null);
    await this.connect(projections);
  }

  async _readLoop(ws) {
    try {
      while (!this._closed && this._ws === ws) {
        const raw = await ws.read();
        if (typeof raw !== "string") throw new Error("Unexpected binary frame");
        this.lastFrameBytes = raw.length;
        const msg = JSON.parse(raw);
        if (msg.type === "res" || msg.type === "pong") {
          const entry = this._pending.get(msg.id);
          if (entry) {
            this._pending.delete(msg.id);
            this.lastLatencyMs = Math.max(0, Date.now() - entry.startedAt);
            this.lastSyncAt = Date.now();
            if (typeof msg.sequence === "number") this.sequence = Math.max(this.sequence, msg.sequence);
            if (msg.type === "pong") entry.resolve(msg);
            else if (msg.ok) entry.resolve(msg.result);
            // Only an answer carries a code. Without one, the service may still have acted.
            else entry.reject(Object.assign(new Error(msg.error?.message || msg.error?.code || "Operation rejected"),
              { code: msg.error?.code || "rejected" }));
            this._emitState();
          }
        } else if (msg.type === "event") {
          if (typeof msg.sequence === "number") this.sequence = Math.max(this.sequence, msg.sequence);
          this.lastSyncAt = Date.now();
          this.onEvent(msg);
        }
      }
    } catch (err) {
      if (this._ws === ws) {
        const reason = String(err?.message ?? err);
        this._dropConnection(reason);
        if (!this._closed) this._setStatus("disconnected", reason);
      }
    }
  }

  expirePending(now = Date.now()) {
    const expired = [];
    for (const [id, entry] of this._pending.entries()) {
      if (entry.deadlineAt <= now) expired.push([id, entry]);
    }
    if (!expired.length) return 0;
    for (const [id, entry] of expired) {
      if (this._pending.delete(id)) {
        entry.reject(new Error(`Request timed out after ${this.rpcTimeoutMs}ms`));
      }
    }
    this._emitState();
    return expired.length;
  }

  async _rpc(inner) {
    if (!this.isConnected()) throw new Error("Not connected to local MAVEN runtime");
    const id = `m-${this._nextMsgId++}`;
    const message = { ...inner, id };
    const startedAt = Date.now();
    const deadlineAt = startedAt + this.rpcTimeoutMs;
    const promise = new Promise((resolve, reject) => {
      this._pending.set(id, { resolve, reject, startedAt, deadlineAt });
    });
    this._emitState();
    try {
      await this._ws.write(JSON.stringify(message));
    } catch (err) {
      this._pending.delete(id);
      this._emitState();
      throw err;
    }
    return promise;
  }

  async request(op, args = {}) {
    return this._rpc({ type: "req", op, args });
  }

  async subscribe(projections, projectId = null) {
    return this._rpc({
      type: "subscribe",
      projections,
      sequence: this.sequence,
      project_id: projectId,
    });
  }

  async unsubscribe(projections = null) {
    if (!this.isConnected()) return null;
    return this._rpc({ type: "unsubscribe", projections });
  }

  async ping() {
    return this._rpc({ type: "ping" });
  }

  async recoverOutcome(requestId) {
    return this.request("ui.outcome.get", { request_id: requestId });
  }

  async close() {
    this._closed = true;
    this._dropConnection("Client closed");
  }
}
