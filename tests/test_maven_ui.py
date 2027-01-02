"""Focused integration tests for MAVEN websockets.asyncio UI adapter, live Store.restrict epochs, daily workflows, and Herdr mods."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from uuid import uuid4

from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import serve as ws_serve
from websockets.exceptions import ConnectionClosed, InvalidStatus

from tests.test_maven_nexus_scope import seed_nexus
from tools.maven import secrets, service, ui
from tools.maven.runtime import Runtime
from tools.maven.store import Store


async def _auth_client(
    ws,
    tkt: dict,
    *,
    send_client_secret: str | None = None,
) -> dict:
    """Execute the 3-step mutual-secret handshake using maintained websockets client."""
    await ws.send(json.dumps({
        "type": "auth.hello",
        "protocol": ui.PROTOCOL_VERSION,
        "ticket_id": tkt["ticket_id"],
    }))
    server_msg = json.loads(await ws.recv())
    if server_msg.get("type") != "auth.server":
        raise PermissionError(f"auth_server_rejected:{server_msg}")
    if server_msg.get("instance_id") != tkt["instance_id"] or server_msg.get("server_secret") != tkt["server_secret"]:
        await ws.close(4403, "server_secret_mismatch")
        raise PermissionError("server_secret_mismatch")
    await ws.send(json.dumps({
        "type": "auth.client",
        "client_secret": tkt["client_secret"] if send_client_secret is None else send_client_secret,
    }))
    ok_msg = json.loads(await ws.recv())
    if ok_msg.get("type") != "auth.ok":
        raise PermissionError(f"auth_client_rejected:{ok_msg}")
    return ok_msg


async def _rpc(ws, payload: dict) -> dict:
    await ws.send(json.dumps(payload))
    return json.loads(await ws.recv())


def _detail_modules(directory: Path, herdr: str = "shim_herdr") -> None:
    """Run the dashboard's actual detail, discussion and version modules with the same disposable UI primitives."""
    (directory / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    with (directory / "shim_base.mjs").open("a", encoding="utf-8") as base:
        base.write("\nexport const Popover = { new: () => ({}) };\n")
    for name in ("details.js", "discuss.js", "reconcile.js", "versions.js"):
        source = (ui._templates_dir() / "mods/maven-nexus" / name).read_text(encoding="utf-8")
        (directory / name).write_text(
            source.replace('from "gpui-kit"', 'from "./shim_kit.mjs"')
                  .replace('from "gpui-base"', 'from "./shim_base.mjs"')
                  .replace('from "herdr"', f'from "./{herdr}.mjs"')
                  .replace('from "./protocol.js"', 'from "./nx_protocol.mjs"')
                  .replace('from "./views.js"', 'from "./views.mjs"'), encoding="utf-8")


# Contract-shaped `reconcile.overview` data, shared by the behavior and render tests.
_RECONCILE_FIXTURE = """
const pid = n => `${String(n).padStart(8, "0")}-0000-4000-8000-000000000000`;
const session = (extra = {}) => ({ harness:"omp", name:"Atlas lead", address:"t2", machine:null, device_id:"here", session_id:"s-1", ...extra });
const coverage = (state = "current", extra = {}) => ({ state, bytes_behind:0, captured_through:"2026-12-29T19:00:00Z", sessions:[], ...extra });
const attempt = (n, state, extra = {}) => ({ run:"run-1", project_id:pid(n), title:`Project ${n}`, state, reason:"", detail:"", started_at:"2026-12-29T19:00:00Z",
  finished_at:null, reviewed_through:null, counts:{ tasks_updated:0, proposals:0, conflicts:0, open_questions:0 }, coverage:null, session:session(), stale:false, ...extra });
const project = (n, extra = {}) => ({ project_id:pid(n), title:`Project ${n}`, workspace:{ path:`/work/p${n}`, device:"Mac" }, state:"active", archived:false,
  last:null, latest:null, coverage:coverage(), ...extra });
const runOf = (attempts, extra = {}) => ({ id:"run-1", state:"waiting", reason:"queued", detail:"Waiting for the session.", active:true, can_cancel:true, all:false,
  count:attempts.length, done:0, projects:attempts, ...session(), ...extra });
const overview = (projects, extra = {}) => ({ device_id:"here", device:"Mac", projects, eligible:projects.filter(p => p.state === "active" && !p.archived).length, batch:null, ...extra });
"""


def _reviewer_without_background(installed):
    """Queue through the real handler. A test must never start a session in the person's Herdr."""
    handler = installed["reviewer"]
    return {**installed, "reviewer": lambda *args: handler(*args)}


class _LiveServiceHarness:
    """Starts actual Runtime + service.serve(ui=True) in an isolated temp root."""

    def __init__(self, root: Path, *, extensions=None) -> None:
        self.root = root
        self.rt = Runtime(root, extensions=extensions)
        self.ready = threading.Event()
        self.thread = threading.Thread(
            target=service.serve,
            args=(self.rt,),
            kwargs={"ui": True, "ready": lambda _s: self.ready.set()},
            daemon=True,
        )

    def __enter__(self) -> _LiveServiceHarness:
        self.thread.start()
        if not self.ready.wait(timeout=5.0):
            raise RuntimeError("MAVEN service did not become ready")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with ui._REGISTRY_LOCK:
                if self.root.resolve() in ui._ACTIVE_HUBS:
                    return self
            time.sleep(0.025)
        raise RuntimeError("UI thread did not register in-process hub")

    def __exit__(self, *_exc) -> None:
        self.rt.stop.set()
        self.thread.join(timeout=5.0)


class MavenUITestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="mh-ui-", dir="/tmp")
        self.root = Path(self._tmp.name).resolve()
        os.chmod(self.root, 0o700)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @unittest.skipUnless(shutil.which("node"), "Node required for disposable Health view")
    def test_health_view_displays_only_connected_runtime_build(self):
        views = (ui._templates_dir() / "mods/maven-nexus/views.js").read_text(encoding="utf-8")
        (self.root / "views.mjs").write_text(
            views.replace('from "gpui-kit"', 'from "./elements.mjs"')
                 .replace('from "gpui-base"', 'from "./elements.mjs"'), encoding="utf-8")
        (self.root / "elements.mjs").write_text("""
export const Input = {}, Scrollbar = {};
export const labels = [];
export function div() {
  const el = new Proxy({
    child(value) { if (typeof value === "string") labels.push(value); return el; },
    when(condition, apply) { return condition ? apply(el) : el; },
  }, { get(target, name) { return target[name] ?? (() => el); } });
  return el;
}
export { div as h_flex, div as v_flex };
""", encoding="utf-8")
        subprocess.run(["node", "--input-type=module", "-e", """
import assert from "node:assert/strict";
import { labels } from "./elements.mjs";
import { densityMetrics, renderHealthView } from "./views.mjs";
const client = { status: "connected", instanceId: "ui-1" };
const health = { build_id: "release-1", mode: "release", dirty: false };
function render() {
  labels.length = 0;
  renderHealthView({ client, reconcilePanel() {}, snapshot: { instance_id: "ui-1", health } }, {}, densityMetrics("compact"));
  return labels.find(label => label.startsWith("Running build:"));
}
assert.equal(render(), "Running build: release-1 · release");
Object.assign(health, { build_id: "fast-dev-123", mode: "fast-dev", dirty: true });
assert.equal(render(), "Running build: fast-dev-123 · fast-dev · DIRTY");
client.status = "disconnected";
assert.equal(render(), "Running build: unverified");
client.status = "connected";
client.instanceId = "ui-2";
assert.equal(render(), "Running build: unverified");
"""], cwd=self.root, check=True, timeout=5)

    # ------------------------------------------------------------------
    # 1. Real Runtime + service.serve: zero disk tokens, upgrade & wire allowlist guards
    # ------------------------------------------------------------------

    def test_service_runtime_upgrade_guards_wire_allowlist_and_zero_disk_tokens(self) -> None:
        with self.assertRaises(ValueError):
            ui.ticket(self.root)

        with _LiveServiceHarness(self.root):
            tkt = service.request(self.root, "ui.ticket", {})
            self.assertEqual(tkt["host"], "127.0.0.1")
            self.assertEqual(tkt["url"], f"ws://127.0.0.1:{tkt['port']}/ws")
            self.assertNotIn("?", tkt["url"])
            self.assertIs(tkt["owner_proof"], False)
            self.assertLessEqual(tkt["expires_at"] - int(time.time()), 15)

            # Confirm NO UI token, secret, or endpoint file exists anywhere on disk under root.
            for p in self.root.rglob("*"):
                rel = p.relative_to(self.root).as_posix()
                for forbidden in ("ui-endpoint", "ticket", "secret", "token"):
                    self.assertNotIn(forbidden, rel)

            # Scope / argument validation via real OS service socket
            with self.assertRaises(ValueError):
                service.request(self.root, "ui.ticket", {"scope": "admin"})
            with self.assertRaises(ValueError):
                service.request(self.root, "ui.ticket", {"scope": "ui.project", "project_id": None})
            with self.assertRaises(ValueError):
                service.request(self.root, "ui.ticket", {"scope": "ui.read_write", "project_id": str(uuid4())})

            async def _check_upgrades_and_wire_policy() -> None:
                url = tkt["url"]
                with self.assertRaises(InvalidStatus) as ctx:
                    async with ws_connect(url, origin="https://evil.example"):
                        pass
                self.assertEqual(ctx.exception.response.status_code, 403)

                with self.assertRaises(InvalidStatus) as ctx:
                    async with ws_connect(f"{url}?secret=1"):
                        pass
                self.assertEqual(ctx.exception.response.status_code, 404)

                with self.assertRaises(InvalidStatus) as ctx:
                    async with ws_connect(url, additional_headers={"Host": f"evil.local:{tkt['port']}"}):
                        pass
                self.assertEqual(ctx.exception.response.status_code, 403)

                for hdr in ({"Authorization": "Bearer x"}, {"Cookie": "sid=1"}):
                    with self.assertRaises(InvalidStatus) as ctx:
                        async with ws_connect(url, additional_headers=hdr):
                            pass
                    self.assertEqual(ctx.exception.response.status_code, 403)

                # Wire allowlist checks: host-only discussion steps & stale inventory.list MUST be rejected;
                # real inventory.health / inventory.global.view MUST succeed!
                async with ws_connect(url) as ws:
                    await _auth_client(ws, tkt)
                    for blocked in ("discussion.read", "discussion.accept", "discussion.hosted", "discussion.release",
                                    "inventory.list", "inbox.open", "inbox.approve", "inbox.execute",
                                    "vault.source_list", "collect.run", "shell.exec"):
                        res = await _rpc(ws, {"type": "req", "id": f"b-{blocked}", "op": blocked, "args": {}})
                        self.assertFalse(res["ok"], f"{blocked} must be rejected on UI wire")
                        self.assertEqual(res["error"]["code"], "forbidden_op")

                    inv_health = await _rpc(ws, {"type": "req", "id": "inv1", "op": "inventory.health", "args": {}})
                    self.assertTrue(inv_health["ok"], f"inventory.health failed: {inv_health}")
                    inv_global = await _rpc(ws, {"type": "req", "id": "inv2", "op": "inventory.global.view", "args": {}})
                    self.assertTrue(inv_global["ok"], f"inventory.global.view failed: {inv_global}")

            asyncio.run(_check_upgrades_and_wire_policy())

        with self.assertRaises(ValueError):
            ui.ticket(self.root)

    # ------------------------------------------------------------------
    # 2. Mutual-secret handshake order, replay, expiry & imposter rejection
    # ------------------------------------------------------------------

    def test_mutual_secret_handshake_replay_expiry_and_imposter_rejection(self) -> None:
        with _LiveServiceHarness(self.root):
            tkt0 = service.request(self.root, "ui.ticket", {})

            async def _scenario() -> None:
                async with ws_connect(tkt0["url"]) as ws:
                    await ws.send(json.dumps({"type": "req", "id": "1", "op": "view.snapshot", "args": {}}))
                    err = json.loads(await ws.recv())
                    self.assertEqual(err["type"], "auth.error")
                    self.assertEqual(err["code"], "auth_required")

                async with ws_connect(tkt0["url"]) as ws:
                    ok = await _auth_client(ws, tkt0)
                    self.assertIs(ok["owner_proof"], False)
                    pong = await _rpc(ws, {"type": "ping", "id": "p1"})
                    self.assertEqual(pong["type"], "pong")

                async with ws_connect(tkt0["url"]) as ws:
                    with self.assertRaises(PermissionError) as ctx:
                        await _auth_client(ws, tkt0)
                    self.assertIn("invalid_or_expired_ticket", str(ctx.exception))

                tkt2 = service.request(self.root, "ui.ticket", {})
                async with ws_connect(tkt2["url"]) as ws:
                    with self.assertRaises(PermissionError) as ctx:
                        await _auth_client(ws, tkt2, send_client_secret="0" * 64)
                    self.assertIn("client_secret_mismatch", str(ctx.exception))

                tkt_exp = ui.ticket(self.root, ttl=1)
                await asyncio.sleep(1.1)
                async with ws_connect(tkt_exp["url"]) as ws:
                    with self.assertRaises(PermissionError) as ctx:
                        await _auth_client(ws, tkt_exp)
                    self.assertIn("invalid_or_expired_ticket", str(ctx.exception))

                imposter_got_secret = False

                async def _imposter(ws):
                    nonlocal imposter_got_secret
                    _hello = json.loads(await ws.recv())
                    await ws.send(json.dumps({
                        "type": "auth.server",
                        "protocol": ui.PROTOCOL_VERSION,
                        "instance_id": tkt0["instance_id"],
                        "server_secret": "f" * 64,
                    }))
                    try:
                        await asyncio.wait_for(ws.recv(), timeout=0.5)
                        imposter_got_secret = True
                    except (ConnectionClosed, asyncio.TimeoutError):
                        pass

                async with ws_serve(_imposter, "127.0.0.1", 0) as imp_srv:
                    imp_port = imp_srv.sockets[0].getsockname()[1]
                    tkt3 = service.request(self.root, "ui.ticket", {})
                    async with ws_connect(f"ws://127.0.0.1:{imp_port}/ws") as ws:
                        with self.assertRaises(PermissionError) as ctx:
                            await _auth_client(ws, tkt3)
                        self.assertIn("server_secret_mismatch", str(ctx.exception))
                self.assertFalse(imposter_got_secret)

            asyncio.run(_scenario())

    # ------------------------------------------------------------------
    # 3. Real Store.restrict() -> live Store.projection_epoch() invalidation
    # ------------------------------------------------------------------

    def test_real_store_restrict_clears_subscribers_ws_outcomes_and_persisted_state(self) -> None:
        with _LiveServiceHarness(self.root):
            proj_a = str(uuid4())
            task_a = str(uuid4())
            service.request(self.root, "project.save", {
                "project_id": proj_a, "id": proj_a, "data": {"title": "Scoped", "state": "active"},
                "expected": None, "request_id": f"p-{uuid4()}",
            })
            service.request(self.root, "task.save", {
                "project_id": proj_a, "id": task_a, "data": {"title": "Confidential", "state": "open", "priority": 1},
                "expected": None, "request_id": f"t-{uuid4()}",
            })

            store_check = Store(self.root)
            try:
                self.assertEqual(store_check.projection_epoch(), 0)
            finally:
                store_check.close()

            async def _epoch_flow() -> None:
                tkt_comp = service.request(self.root, "ui.ticket", {"scope": "ui.project", "project_id": proj_a})
                tkt_nx = service.request(self.root, "ui.ticket", {})

                async with ws_connect(tkt_comp["url"]) as ws_comp, ws_connect(tkt_nx["url"]) as ws_nx:
                    await _auth_client(ws_comp, tkt_comp)
                    await _auth_client(ws_nx, tkt_nx)

                    # Subscribe Nexus at live sequence so we can verify subscriber invalidation on Store.restrict()
                    snap0 = await _rpc(ws_nx, {"type": "req", "id": "sn0", "op": "view.snapshot", "args": {}})
                    self.assertEqual(snap0["result"]["policy_epoch"], 0)
                    sub_nx = await _rpc(ws_nx, {"type": "subscribe", "id": "sub0", "projections": ["tasks"], "sequence": snap0["result"]["sequence"]})
                    self.assertTrue(sub_nx["ok"])

                    # Epoch 0: project client writes task, Nexus saves draft
                    cur_list = await _rpc(ws_comp, {"type": "req", "id": "l1", "op": "task.list", "args": {"project_id": proj_a}})
                    rev0 = cur_list["result"]["items"][0]["revision"]
                    ws_req = f"ep-req-{uuid4()}"
                    sres = await _rpc(ws_comp, {
                        "type": "req", "id": "s1", "op": "task.save",
                        "args": {
                            "project_id": proj_a, "id": task_a,
                            "data": {"title": "Confidential v2", "state": "in_progress", "priority": 1},
                            "expected": rev0, "request_id": ws_req,
                        },
                    })
                    self.assertTrue(sres["ok"])
                    # Drain the task.save change event on ws_nx before testing Store.restrict()
                    _ev_save = json.loads(await asyncio.wait_for(ws_nx.recv(), timeout=3.0))
                    self.assertEqual(_ev_save["kind"], "changed")
                    self.assertEqual([item["id"] for item in _ev_save["items"]], [task_a])
                    self.assertGreater(_ev_save["sequence"], sub_nx["result"]["sequence"])

                    # Same scope/project at epoch 0 recovers cached outcome; different scope cannot
                    ok_same = await _rpc(ws_comp, {"type": "req", "id": "o1", "op": "ui.outcome.get", "args": {"request_id": ws_req}})
                    self.assertTrue(ok_same["result"]["found"])
                    ok_other = await _rpc(ws_nx, {"type": "req", "id": "o2", "op": "ui.outcome.get", "args": {"request_id": ws_req}})
                    self.assertFalse(ok_other["result"]["found"])

                    # Persist UI draft at epoch 0
                    self.assertTrue((await _rpc(ws_nx, {
                        "type": "req", "id": "d1", "op": "ui.state.save",
                        "args": {
                            "view_id": "nexus", "activity": "inbox", "project_id": proj_a,
                            "selection": [{"id": task_a, "row": 1}], "pinned_ids": [task_a],
                            "draft": {"title": "Sensitive unsent draft"},
                        },
                    }))["ok"])

                    # === Trigger REAL Store.restrict(...) to advance live Store.projection_epoch() ===
                    def _do_restrict() -> int:
                        s = Store(self.root)
                        try:
                            s.restrict("project", proj_a, devices=["revoked-peer-1"])
                            return s.projection_epoch()
                        finally:
                            s.close()

                    new_epoch = await asyncio.to_thread(_do_restrict)
                    self.assertGreater(new_epoch, 0)

                    # 1. Subscribed WS client receives real gap event (policy_epoch_changed)
                    gap_ev = json.loads(await asyncio.wait_for(ws_nx.recv(), timeout=3.0))
                    self.assertEqual(gap_ev["type"], "event")
                    self.assertEqual(gap_ev["kind"], "gap")
                    self.assertEqual(gap_ev["reason"], "policy_epoch_changed")

                    # 2. In-memory WS outcome cache is invalidated BEFORE reuse
                    after_ep = await _rpc(ws_comp, {"type": "req", "id": "o4", "op": "ui.outcome.get", "args": {"request_id": ws_req}})
                    self.assertFalse(after_ep["result"]["found"])
                    self.assertTrue(after_ep["result"]["invalidated"])
                    self.assertEqual(after_ep["result"]["policy_epoch"], new_epoch)

                    replay_ep = await _rpc(ws_comp, {
                        "type": "req", "id": "o5", "op": "task.save",
                        "args": {
                            "project_id": proj_a, "id": task_a,
                            "data": {"title": "Confidential v2", "state": "in_progress", "priority": 1},
                            "expected": rev0, "request_id": ws_req,
                        },
                    })
                    self.assertFalse(replay_ep["ok"])
                    self.assertEqual(replay_ep["error"]["code"], "policy_epoch_changed")

                    # 3. Persisted ui_view_state drafts/selection/pins scrubbed BEFORE serving
                    st_after = await _rpc(ws_nx, {"type": "req", "id": "d4", "op": "ui.state.get", "args": {"view_id": "nexus"}})
                    self.assertEqual(st_after["result"]["draft"], {})
                    self.assertEqual(st_after["result"]["selection"], [])
                    self.assertEqual(st_after["result"]["pinned_ids"], [])
                    self.assertIsNone(st_after["result"]["project_id"])
                    self.assertEqual(st_after["result"]["policy_epoch"], new_epoch)

            asyncio.run(_epoch_flow())

    # ------------------------------------------------------------------
    # 4. Current source Inbox, local queue, Calendar, task editing and Focus
    # ------------------------------------------------------------------

    def test_daily_work_inbox_calendar_tasks_focus_and_disposable_gpui_render(self) -> None:
        try:
            import maven_nexus  # type: ignore[import-not-found]
            from maven_nexus import calendar as cal_mod, vault as vault_mod
        except ImportError:
            self.skipTest("maven_nexus private package not on PYTHONPATH")

        # Seed synthetic local Vault messages & Calendar sources/events/mirrors (zero live providers/credentials)
        proj_a = str(uuid4())
        task_prereq = str(uuid4())
        task_main = str(uuid4())
        s0 = Store(self.root)
        try:
            vault_mod.handle(s0, "vault.source_upsert", {"source": "gmail:work@example.org", "enabled": True})
            vault_mod.handle(s0, "vault.source_upsert", {"source": "gmail:other@example.org", "enabled": False})
            vault_mod.handle(s0, "vault.write", {
                "source": "gmail:work@example.org",
                "expected_revision": 0,
                "cursor": {"history_id": "100"},
                "items": [
                    {
                        "id": "msg-1",
                        "deleted": False,
                        "subject": "Quarterly security review",
                        "sender": "sec@example.org",
                        "received_at": "2026-12-22T08:00:00Z",
                        "labels": ["INBOX"],
                        "body": "Please review findings before Friday.",
                    },
                    {
                        "id": "msg-2",
                        "deleted": False,
                        "subject": "Vendor newsletter",
                        "sender": "news@example.org",
                        "received_at": "2026-12-22T08:05:00Z",
                        "labels": ["INBOX"],
                        "body": "Monthly product digest.",
                    },
                    {
                        "id": "msg-3",
                        "deleted": False,
                        "subject": "Board deck notes",
                        "sender": "ops@example.org",
                        "received_at": "2026-12-22T08:10:00Z",
                        "labels": ["INBOX"],
                        "body": "Slide 4 updated.",
                    },
                    {
                        "id": "msg-4",
                        "deleted": False,
                        "subject": "Incident postmortem draft",
                        "sender": "sre@example.org",
                        "received_at": "2026-12-22T08:15:00Z",
                        "labels": ["INBOX"],
                        "body": "Action items attached.",
                    },
                    {
                        "id": "msg-5",
                        "deleted": False,
                        "subject": "Budget signoff",
                        "sender": "fin@example.org",
                        "received_at": "2026-12-22T08:20:00Z",
                        "labels": ["INBOX"],
                        "body": "Ready for review.",
                    },
                ],
            })
            cal_mod.handle(s0, "calendar.ingest", {
                "adapter": "dashboard",
                "now": "2026-12-22T09:00:00Z",
                "snapshot": {
                    "window": {"start": "2026-12-22T00:00:00Z", "end": "2026-12-23T00:00:00Z"},
                    "calendars": [
                        {
                            "id": "cal:work",
                            "label": "Work Calendar",
                            "status": "ok",
                            "events": [
                                {
                                    "id": "ev-real-1",
                                    "title": "Design Review",
                                    "start": "2026-12-22T14:00:00Z",
                                    "end": "2026-12-22T15:00:00Z",
                                    "availability": "busy",
                                    "mirror": False,
                                },
                            ],
                        },
                        {
                            "id": "cal:corp-mirror",
                            "label": "Corp Mirror",
                            "status": "ok",
                            "events": [
                                {
                                    "id": "ev-mir-1",
                                    "title": "Busy",
                                    "start": "2026-12-22T14:00:00Z",
                                    "end": "2026-12-22T15:00:00Z",
                                    "availability": "busy",
                                    "mirror": True,
                                },
                            ],
                        },
                    ],
                },
            })
        finally:
            s0.close()

        captured: dict = {}
        with closing(Store(self.root)) as nexus_store:
            seed_nexus(nexus_store, str(uuid4()), Path(self.enterContext(tempfile.TemporaryDirectory())).resolve())
        with _LiveServiceHarness(self.root, extensions=_reviewer_without_background(maven_nexus.adapters())):
            service.request(self.root, "project.save", {
                "project_id": proj_a, "id": proj_a, "data": {"title": "Daily Ops", "state": "active"},
                "expected": None, "request_id": f"p-{uuid4()}",
            })

            async def _daily_flow() -> None:
                tkt = service.request(self.root, "ui.ticket", {})
                async with ws_connect(tkt["url"]) as ws:
                    await _auth_client(ws, tkt)

                    async def call(op, **args):
                        reply = await _rpc(ws, {"type": "req", "id": str(uuid4()), "op": op, "args": args})
                        self.assertTrue(reply["ok"], f"{op} failed: {reply}")
                        return reply["result"]

                    source = "gmail:work@example.org"
                    for scope, error in (("ui.project", "scope_violation"), ("ui.read", "read_only_scope")):
                        opts = {"scope": scope}
                        if scope == "ui.project":
                            opts["project_id"] = proj_a
                        restricted = service.request(self.root, "ui.ticket", opts)
                        async with ws_connect(restricted["url"]) as client:
                            await _auth_client(client, restricted)
                            for op in ("collect.sync", "collect.configure", "inbox.decide", "reviewer.add"):
                                denied = await _rpc(client, {"type":"req", "id":str(uuid4()), "op":op,
                                    "args":{"source":source, "request_id":str(uuid4())}})
                                self.assertEqual(denied["error"]["code"], error)
                    aggregate = await _rpc(ws, {"type":"req", "id":"all", "op":"inbox.list", "args":{}})
                    self.assertFalse(aggregate["ok"])
                    sources = (await call("collect.sources"))["sources"]
                    self.assertEqual({s["source"] for s in sources}, {source, "gmail:other@example.org"})
                    for row in sources:
                        self.assertEqual(row["coverage"], {"unavailable": 0, "indexing": 0, "other": 0})
                        self.assertEqual(row["open_gaps"], 0)
                    other = next(s for s in sources if s["source"] != source)
                    self.assertFalse(other["enabled"])
                    saved = await call("collect.configure", source=other["source"], expected=other["revision"],
                                       label="Offline account", request_id=str(uuid4()))
                    self.assertIn("Offline account", [s["label"] for s in saved["sources"]])
                    self.assertFalse((await _rpc(ws, {"type": "req", "id": "stale-cfg", "op": "collect.configure",
                        "args": {"source": other["source"], "expected": other["revision"], "enabled": True,
                                 "request_id": str(uuid4())}}))["ok"])
                    page = dict(source=source, view="inbox", page=1, page_size=2)
                    first = await call("inbox.list", **page)
                    self.assertEqual(first["pagination"]["total"], 5)
                    self.assertEqual(first["pagination"]["total_pages"], 3)
                    second = await call("inbox.list", **dict(page, page=2))
                    self.assertTrue({r["key"] for r in first["rows"]}.isdisjoint(r["key"] for r in second["rows"]))
                    hits = await call("inbox.list", **page, query="Quarterly security")
                    self.assertEqual([r["title"] for r in hits["rows"]], ["Quarterly security review"])
                    self.assertEqual((await call("inbox.list", **dict(page, source=other["source"])))["rows"], [])

                    def targets(result):
                        return [{"key": r["key"], "row_revision": r["row_revision"]} for r in result["rows"]]
                    current = targets(first)
                    item = await call("inbox.get", source=source, **current[0])
                    self.assertEqual(item["row"]["key"], current[0]["key"])
                    added = await call("reviewer.add", source=source, targets=current)
                    self.assertEqual((added["result"]["added"], added["waiting"], added["read"]), (2, 2, 0))
                    self.assertEqual((await call("reviewer.add", source=source, targets=current))["result"]["already"], 2)
                    captured["reviewer"] = {**await call("reviewer.status"), "terminal": "t9"}

                    await call("inbox.decide", source=source, targets=current, action="trash",
                               read_state="read", add_projects=[proj_a], request_id=str(uuid4()))
                    queued = await call("inbox.list", **page, filter="queued")
                    self.assertEqual(queued["queued_count"], 2)
                    self.assertTrue(all(r["queued"] and proj_a in r["project_ids"] for r in queued["rows"]))
                    self.assertFalse((await _rpc(ws, {"type": "req", "id": "bad-revision", "op": "inbox.decide",
                        "args": {"source": source, "targets": [targets(queued)[0], current[1]],
                                 "action": "none", "read_state": None, "request_id": str(uuid4())}}))["ok"])
                    prev = await call("inbox.preview", source=source, targets=targets(queued))
                    self.assertEqual(prev["row_count"], 2)
                    self.assertEqual({effect["row_key"] for effect in prev["effects"]}, {r["key"] for r in current})
                    captured.update(inbox_list=await call("inbox.list", **page), inbox_preview=prev,
                                    sources=saved["sources"], source=next(s for s in sources if s["source"] == source))
                    await call("inbox.decide", source=source, targets=targets(queued), action="none",
                               read_state=None, request_id=str(uuid4()))
                    self.assertEqual((await call("inbox.list", **page, filter="queued"))["rows"], [])

                    # Only changed Vault evidence updates a queued conversation, not a local mail choice.
                    fresh = targets(await call("inbox.list", **page))
                    self.assertEqual((await call("reviewer.add", source=source, targets=fresh))["result"]["already"], 2)
                    sdb = Store(self.root)
                    try:
                        msg = item["messages"][0]
                        vault_mod.handle(sdb, "vault.write", {"source": source, "expected_revision": 1,
                            "cursor": {"history_id": "101"}, "items": [{"id": msg["id"], "deleted": False,
                            "received_at": msg["received_at"], "labels": ["INBOX"], "subject": "Updated",
                            "sender": "edited@example.org", "body": "Changed in Vault"}]})
                    finally:
                        sdb.close()
                    stale = (await call("reviewer.add", source=source, targets=fresh))["result"]
                    self.assertEqual((stale["changed"], stale["already"]), (1, 1))
                    newest = (await call("reviewer.add", source=source, targets=targets(await call("inbox.list", **page))))["result"]
                    self.assertEqual((newest["updated"], newest["already"]), (1, 1))

                    # 4. Calendar overlays & hide_mirrors toggle via real calendar.list & calendar.source.list
                    srcs = await _rpc(ws, {"type": "req", "id": "cal0", "op": "calendar.source.list", "args": {}})
                    self.assertTrue(srcs["ok"])
                    cal_hidden_m = await _rpc(ws, {
                        "type": "req", "id": "cal1", "op": "calendar.list",
                        "args": {"date": "2026-12-22", "view": "day", "hide_mirrors": True},
                    })
                    cal_shown_m = await _rpc(ws, {
                        "type": "req", "id": "cal2", "op": "calendar.list",
                        "args": {"date": "2026-12-22", "view": "day", "hide_mirrors": False},
                    })
                    self.assertTrue(cal_hidden_m["ok"] and cal_shown_m["ok"], f"calendar.list failed: {cal_hidden_m} / {cal_shown_m}")
                    self.assertEqual(len(cal_hidden_m["result"]["rows"]), 1)
                    self.assertEqual(len(cal_shown_m["result"]["rows"]), 2)
                    cal_overlay = await _rpc(ws, {
                        "type": "req", "id": "cal3", "op": "calendar.list",
                        "args": {"date": "2026-12-22", "view": "day", "hide_mirrors": False, "source_ids": ["cal:work"]},
                    })
                    self.assertEqual(len(cal_overlay["result"]["rows"]), 1)
                    self.assertEqual(cal_overlay["result"]["rows"][0]["source_id"], "cal:work")
                    captured["cal_sources"] = srcs["result"].get("sources") or srcs["result"].get("items") or []
                    captured["cal_rows"] = cal_shown_m["result"]["rows"]

                    # 5. Tasks: due date, blocker (blocked_by + blocker_note), complete -> reopen, and focus.save!
                    t1 = await _rpc(ws, {
                        "type": "req", "id": "tk1", "op": "task.save",
                        "args": {
                            "project_id": proj_a, "id": task_prereq,
                            "data": {"title": "Prereq audit", "state": "open", "priority": 2, "due": "2026-12-28"},
                            "expected": None, "request_id": f"t1-{uuid4()}",
                        },
                    })
                    self.assertTrue(t1["ok"])
                    t2 = await _rpc(ws, {
                        "type": "req", "id": "tk2", "op": "task.save",
                        "args": {
                            "project_id": proj_a, "id": task_main,
                            "data": {
                                "title": "Ship native workspace",
                                "state": "blocked",
                                "priority": 1,
                                "due": "2026-12-31",
                                "blocked_by": [task_prereq],
                                "blocker_note": "Waiting on prereq audit",
                            },
                            "expected": None, "request_id": f"t2-{uuid4()}",
                        },
                    })
                    self.assertTrue(t2["ok"])

                    # Complete then REOPEN prereq task
                    t1_rev = t1["result"]["revision"]
                    t1_done = await _rpc(ws, {
                        "type": "req", "id": "tk3", "op": "task.save",
                        "args": {
                            "project_id": proj_a, "id": task_prereq,
                            "data": {"title": "Prereq audit", "state": "completed", "priority": 2, "due": "2026-12-28"},
                            "expected": t1_rev, "request_id": f"t3-{uuid4()}",
                        },
                    })
                    self.assertTrue(t1_done["ok"])
                    t1_reopen = await _rpc(ws, {
                        "type": "req", "id": "tk4", "op": "task.save",
                        "args": {
                            "project_id": proj_a, "id": task_prereq,
                            "data": {"title": "Prereq audit", "state": "open", "priority": 2, "due": "2026-12-28"},
                            "expected": t1_done["result"]["revision"], "request_id": f"t4-{uuid4()}",
                        },
                    })
                    self.assertTrue(t1_reopen["ok"])
                    self.assertEqual(t1_reopen["result"]["data"]["state"], "open")

                    # Pin task to focus via real focus.save (active=True), then unpin via active=False (no deletion!)
                    fpin = await _rpc(ws, {
                        "type": "req", "id": "fc1", "op": "focus.save",
                        "args": {
                            "project_id": proj_a, "id": f"focus-{task_prereq}",
                            "data": {"task": task_prereq, "title": "Prereq audit", "active": True},
                            "expected": None, "request_id": f"fc-{uuid4()}",
                        },
                    })
                    self.assertTrue(fpin["ok"], f"focus.save failed: {fpin}")
                    flist = await _rpc(ws, {"type": "req", "id": "fc2", "op": "focus.list", "args": {}})
                    self.assertTrue(flist["ok"])
                    self.assertEqual(len(flist["result"]["items"]), 1)
                    captured["focus_items"] = flist["result"]["items"]

                    # Unpin via focus.save active:false (record preserved, not deleted!)
                    funpin = await _rpc(ws, {
                        "type": "req", "id": "fc3", "op": "focus.save",
                        "args": {
                            "project_id": proj_a, "id": f"focus-{task_prereq}",
                            "data": {"task": task_prereq, "title": "Prereq audit", "active": False},
                            "expected": fpin["result"]["revision"], "request_id": f"fcu-{uuid4()}",
                        },
                    })
                    self.assertTrue(funpin["ok"], f"focus unpin failed: {funpin}")
                    flist2 = await _rpc(ws, {"type": "req", "id": "fc4", "op": "focus.list", "args": {}})
                    self.assertEqual(len(flist2["result"]["items"]), 1)
                    self.assertIs(flist2["result"]["items"][0]["data"]["active"], False)

                    captured["snapshot"] = (await _rpc(ws, {"type": "req", "id": "sn9", "op": "view.snapshot", "args": {}}))["result"]
                    self.assertFalse(captured["snapshot"].get("inbox"))

            asyncio.run(_daily_flow())

        # Render actual captured real-runtime data through isolated HERDR_APP_HOME herdr-app check --print-spec
        herdr_bin = shutil.which("herdr-app")
        if herdr_bin is None:
            self.skipTest("herdr-app binary not installed")

        info = ui._templates_info("all")
        iso_home = self.root / "herdr-daily"
        shutil.copytree(Path(info["base_dir"]) / "mods", iso_home / "mods")
        shutil.copytree(Path(info["base_dir"]) / "layouts", iso_home / "layouts")
        shutil.copytree(Path(info["base_dir"]) / "themes", iso_home / "themes")
        env = {**os.environ, "HERDR_APP_HOME": str(iso_home)}

        # Verify unmodified mods pass cleanly
        r = subprocess.run([herdr_bin, "check", str(iso_home / "mods/maven-nexus")], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, f"Nexus check failed: {r.stdout}\n{r.stderr}")

        # Verify materialized spec with real captured daily-work state (zero raw JSON / [object Object])
        nx_dir = iso_home / "mods" / "maven-nexus"
        (nx_dir / "main.js").rename(nx_dir / "orig_main.js")
        (nx_dir / "main.js").write_text(
            f"""
import {{ View }} from "gpui-kit";
import {{ v_flex, InputState, ScrollHandle }} from "gpui-base";
import {{ theme }} from "herdr";
import MavenNexus from "./orig_main.js";
import {{ densityMetrics, renderTodayView, renderInboxView, renderCalendarView, renderProjectsView, renderHealthView, renderDetail }} from "./views.js";
import {{ renderDiscussions }} from "./discuss.js";

const DATA = {json.dumps(captured)};

export default class DailySpecCheck extends View {{
  init(p, cx) {{
    this.nx = new MavenNexus();
    this.nx.init(p, cx);
    this.nx.snapshot = DATA.snapshot;
    this.nx.client.isConnected = () => true;
    this.nx.inboxPageSize = 2;
    Object.assign(this.nx.inbox, DATA.inbox_list, {{ meta: DATA.source, sources: DATA.sources,
      queuedCount: DATA.inbox_list.queued_count, preview: DATA.inbox_preview,
      checked: new Map(DATA.inbox_list.rows.map(row => [row.key, row.row_revision])) }});
    this.nx.inbox.rows = [...DATA.inbox_list.rows, {{ ...DATA.inbox_list.rows[0], key:"withheld", withheld:true,
      title:"Email withheld: may contain a credential. Open it in your mail app." }}];
    this.nx.detailFolderInput = this.nx.inboxFolderInput;
    this.nx.sourceSettings(cx);
    this.nx.discussions = [{{ id:"d1", state:"waiting", reason:"busy", detail:"Waiting for its turn to finish.", count:2, tasks:true,
      harness:"omp", name:"atlas-leader", active:true, can_cancel:true, address:"box/t4", machine:"box" }}];
    this.nx.selectedTasks.set("picked", DATA.snapshot.tasks[0]);
    const session = (group, name, disabled = null) => ({{ group, name, disabled, harness:"agy", project:"Atlas", activity:"idle",
      address:"t0", machine:"" }});
    this.nx.discuss = {{ key:"projects-tasks", items:[1], input:InputState.new({{ placeholder:"Search sessions" }}), scroll:ScrollHandle.new(),
      sessions:[session("project","Same project"), session("nexus","Portfolio"), session("other","Elsewhere","Works in Beta, not Atlas.")],
      machines:[{{ name:"away", state:"offline" }}], checking:new Set(), showAll:true, error:"",
      start:{{ title:"Atlas", folders:[{{ id:"w", path:"/work/atlas" }}], harnesses:["omp"], reason:null }} }};
    this.nx.reviewer = DATA.reviewer;
    this.nx.client.scope = "ui.read_write";
    this.nx.calendarSources = DATA.cal_sources;
    this.nx.calendarRows = DATA.cal_rows;
    this.nx.calHideMirrors = false;
    this.nx.focusItems = DATA.focus_items;
    this.nx.toggleEditTask(DATA.snapshot.tasks[0], cx);
  }}
  render() {{
    const t = theme();
    const m = densityMetrics("comfortable");
    return v_flex().size_full()
      .child(renderDiscussions(this.nx, t, m))
      .child(renderInboxView(this.nx, t, m))
      .child(renderInboxView(Object.assign(Object.create(this.nx), {{ inbox: {{ ...this.nx.inbox, settings:null, choosing:true }} }}), t, m))
      .child(renderDetail(this.nx, t, m, {{ kind: "task", record: DATA.snapshot.tasks[0], extra: {{}} }}))
      .child(renderDetail(this.nx, t, m, {{ kind: "inbox", record: DATA.inbox_list.rows[0],
        extra: {{ inbox: this.nx.inbox }},
        messages: [{{ subject: "Full letter", body: "Full body beyond the excerpt" }}] }}))
      .child(renderTodayView(this.nx, t, m))
      .child(renderInboxView(Object.assign(Object.create(this.nx), {{ inbox: {{ ...this.nx.inbox, settings:null }} }}), t, m))
      .child(renderCalendarView(this.nx, t, m))
      .child(renderProjectsView(this.nx, t, m))
      .child(renderHealthView(this.nx, t, m));
  }}
}}
""",
            encoding="utf-8",
        )
        spec_res = subprocess.run([herdr_bin, "check", str(nx_dir), "--print-spec"], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(spec_res.returncode, 0, f"daily spec check failed:\n{spec_res.stdout}\n{spec_res.stderr}")
        spec = spec_res.stdout
        for needle in (
            "PINNED FOCUS",
            "This conversation only",
            "Full body beyond the excerpt",
            "Unpin",
            "Change source",
            "work@example.org",
            "Last success:",
            "Synced",
            "Automatic:",
            "Settings & troubleshoot",
            "Save source",
            "1Password settings",
            "Recheck",
            "other@example.org",
            "Offline account",
            "Sync Source",
            "Page 1 of 3",
            "← Previous",
            "Next →",
            "Add to Inbox Reviewer (2)",
            "2 checked on this page",
            "Changes wait here until you apply them.",
            "Email withheld: may contain a credential. Open it in your mail app.",
            "Discuss with…",
            "2 tasks · atlas-leader on box",
            "Waiting for its turn to finish.",
            "Same project",
            "Nexus portfolio",
            "Works in Beta, not Atlas.",
            "away: offline",
            "Start new project session",
            "New Antigravity",
            "Link project…",
            "Unread",
            "Trash",
            "Move to…",
            "Clear queued",
            "Queued (2)",
            "Show queued changes",
            "Only the owner can apply mailbox changes outside Inbox.",
            "Mirrors: Shown",
            "Work Calendar",
            "MIRROR",
            "due 2026-12-31",
            "Waiting on prereq audit",
            "Due (YYYY-MM-DD):",
            "Blocker note:",
            "ENABLED CAPABILITIES",
        ):
            self.assertIn(needle, spec)
        self.assertNotIn("[object Object]", spec)
        self.assertNotIn('{"', spec)
        self.assertNotIn('["', spec)
        # The reviewer is working normally, so the Inbox does not mention its state.
        self.assertNotIn("Inbox Reviewer:", spec)
        self.assertNotIn("Refresh stored data", spec)

        # Render source states independently of the real fixture's local collector hold.
        (nx_dir / "main.js").write_text("""
import { View } from "gpui-kit";
import { v_flex, InputState } from "gpui-base";
import { theme } from "herdr";
import MavenNexus from "./orig_main.js";
import { densityMetrics, renderInboxView } from "./views.js";
export default class CoverageCheck extends View {
  init(p, cx) {
    this.nx = new MavenNexus();
    this.nx.init(p, cx);
    this.nx.snapshot = {health:{extensions:["inbox","collect"]}};
    this.nx.client.isConnected = () => true;
    this.nx.sourceLabelInput = InputState.new({value:"", placeholder:"Source label"});
  }
  render() {
    const base = {source:"gmail:me@example.test", label:"gmail:me@example.test", account:"me@example.test", provider:"gmail",
      enabled:true, supported:true, can_sync:true, revision:"r", health:"healthy", open_gaps:0,
      last_sync_at:new Date(Date.now() - 200000).toISOString(), coverage:{unavailable:0, indexing:0, other:0}};
    const row = (key, project_ids) => ({key, source:base.source, row_revision:"1", title:`Mail ${key}`, project_ids});
    const scene = (name, {meta, inbox, ...ctx} = {}) => v_flex().child(`<<${name}>>`).child(renderInboxView(
      Object.assign(Object.create(this.nx), {snapshot:{projects:[{id:"p1", data:{title:"Atlas", state:"active"}}],
        health:{extensions:["inbox","collect","reviewer"]}}, ...ctx,
        inbox:{...this.nx.inbox, rows:[row("a", ["p1"]), row("b", [])], checked:new Map(), meta:{...base, ...meta}, ...inbox}}),
      theme(), densityMetrics("comfortable")));
    const reviewer = {status:"idle", detail:"", waiting:0, read:9, changed:0, restricted:0};
    const failed = {...reviewer, status:"failed", detail:"The reviewer did not start."};
    const picked = {checked:new Map([["a", "1"]])};
    const scenes = [
      scene("quiet", {reviewer}),
      scene("problem", {reviewer:{...failed, changed:2}}),
      scene("dismissed", {reviewer:failed, reviewerDismissed:"Inbox Reviewer: The reviewer did not start."}),
      scene("error", {inbox:{error:"Refresh failed."}}),
      scene("rechecking", {meta:{rechecking:true, next_action:"Local 1Password check did not finish."}}),
      scene("held", {meta:{hold:"Check 1Password link", can_sync:false, next_action:"MSS link requires exact vault and item IDs."}}),
      scene("filters", {inbox:{filter:"held", queuedCount:3, heldCount:0}}),
      scene("picked", {inbox:picked}),
      scene("target", {inbox:{...picked, moving:true}, inboxTargetProjectId:"p1"}),
      scene("end"),
    ];
    const show = (health, other = 0, open = false) => {
      const meta = {source:"gmail:fixture", account:"fixture", provider:"gmail", local:false, enabled:true,
        supported:true, can_sync:true, revision:"current", routing_conflict:open, schedule_hold:open ? "Choose a timer host." : null,
        health, last_sync_at:"2026-01-02", open_gaps:5 + other,
        coverage:{unavailable:3, indexing:2, other, details:"private-gap-id"}};
      this.nx.inbox.meta = meta;
      this.nx.inbox.settings = open ? {enabled:true, original:meta} : null;
      return renderInboxView(this.nx, theme(), densityMetrics("comfortable"));
    };
    return v_flex().children(scenes).child(show("healthy", 0, true)).child(show("healthy", 4))
      .children(["partial","failed","stale","delayed","offline","auth_required"].map(h => show(h)));
  }
}
""", encoding="utf-8")
        checked = subprocess.run([herdr_bin, "check", str(nx_dir), "--print-spec"], env=env,
                                 capture_output=True, text=True, timeout=15)
        self.assertEqual(checked.returncode, 0, f"source state check failed:\n{checked.stdout}\n{checked.stderr}")
        rendered = checked.stdout

        def scene(name):
            return rendered.split(f"<<{name}>>", 1)[1].split("<<", 1)[0]

        quiet = scene("quiet")
        self.assertIn("me@example.test · gmail", quiet)
        self.assertEqual(quiet.count("me@example.test"), 1)
        self.assertIn("Synced 3 min ago", quiet)
        self.assertEqual(quiet.count("Project: "), 1)
        self.assertIn("Project: Atlas", quiet)
        for hidden in ("Inbox Reviewer", "Try again", "Coverage", "Other gaps", "Held", "Queued", "Trash", "1Password"):
            self.assertNotIn(hidden, quiet)
        self.assertIn("Inbox Reviewer: 2 changed, add again. The reviewer did not start.", scene("problem"))
        self.assertNotIn("The reviewer did not start.", scene("dismissed"))
        self.assertIn("Try again", scene("error"))
        self.assertIn("Checking 1Password access again…", scene("rechecking"))
        self.assertNotIn("may be incomplete", scene("rechecking"))
        self.assertNotIn("Held", scene("rechecking"))
        self.assertIn("Held", scene("held"))
        self.assertIn("Check 1Password link. MSS link requires exact vault and item IDs.", scene("held"))
        self.assertIn("Held", scene("filters"))
        self.assertIn("Queued (3)", scene("filters"))
        for action in ("Add to Inbox Reviewer (1)", "Link project…", "Read", "Unread", "Trash", "Move to…",
                       "Changes wait here until you apply them."):
            self.assertIn(action, scene("picked"))
        self.assertNotIn("Link to", scene("picked"))
        self.assertIn("Link to Atlas", scene("target"))
        self.assertIn("Change project", scene("target"))
        self.assertEqual(rendered.count("Coverage: 5 unresolved gap(s) in stored data."), 1)
        self.assertIn("Automatic: Route conflict", rendered)
        self.assertIn("Choose a timer host. Sync Source still runs once here.", rendered)
        self.assertNotIn("Sync on the assigned machine", rendered)
        self.assertEqual(rendered.count("Unavailable message history: 3. This does not prove deletion."), 1)
        self.assertEqual(rendered.count("Indexing gaps: 2."), 1)
        self.assertEqual(rendered.count("Other gaps needing attention: 4"), 1)
        self.assertEqual(rendered.split("<<end>>", 1)[1].count("Showing stored data; sync may be incomplete."), 6)
        self.assertNotIn("private-gap-id", rendered)

    # ------------------------------------------------------------------
    # 5. _resolve_context safety: ambiguous IDs, unsafe kinds, no raw payloads,
    #    never stage partial, preserve task numbering
    # ------------------------------------------------------------------

    def test_resolve_context_ambiguity_safe_kinds_no_partial_staging_and_task_numbering(self) -> None:
        store = Store(self.root)
        try:
            p1 = str(uuid4())
            p2 = str(uuid4())
            shared_id = "dup-task-id"
            unique_task = str(uuid4())

            store.put(p1, "project", p1, {"title": "P1", "state": "active"}, expected=None, request_id=f"r-{uuid4()}")
            store.put(p2, "project", p2, {"title": "P2", "state": "active"}, expected=None, request_id=f"r-{uuid4()}")
            # Same record ID in two projects -> AMBIGUOUS (must never silently pick first match!)
            store.put(p1, "task", shared_id, {"title": "Task in P1", "state": "open", "priority": 2}, expected=None, request_id=f"r-{uuid4()}")
            store.put(p2, "task", shared_id, {"title": "Task in P2", "state": "open", "priority": 2}, expected=None, request_id=f"r-{uuid4()}")
            store.put(p1, "task", unique_task, {"title": "Unique private note body", "state": "open", "priority": 1, "notes": "SUPER_PRIVATE_BODY"}, expected=None, request_id=f"r-{uuid4()}")
            # Unsafe kinds (secrets, authority, effects, credentials) must NEVER be resolved!
            store.put(p1, "secret", "sec-1", {"value": "top-secret"}, expected=None, request_id=f"r-{uuid4()}")
            store.put(p1, "effect", "eff-1", {"grant": "g-1"}, expected=None, request_id=f"r-{uuid4()}")
            store.put(p1, "authority", "auth-1", {"token": "t-1"}, expected=None, request_id=f"r-{uuid4()}")

            # 1. Ambiguous ID + unsafe kinds + valid task with preserved integer row number 7
            ctx = ui.handle(store, "ui.context.resolve", {
                "selection_ids": [unique_task, shared_id, "sec-1", "eff-1", "auth-1"],
                "row_numbers": {unique_task: 7},
            })
            self.assertEqual(ctx["status"], "partial")
            self.assertEqual(ctx["ambiguous_ids"], [shared_id])
            self.assertEqual(ctx["missing_ids"], ["sec-1", "eff-1", "auth-1"])
            self.assertEqual(len(ctx["loaded"]), 1)
            entry = ctx["loaded"][0]
            self.assertEqual(set(entry.keys()), {"id", "kind", "project_id", "revision", "row"})
            self.assertEqual(entry["id"], unique_task)
            self.assertEqual(entry["row"], 7)
            self.assertIs(type(entry["row"]), int)
            # No raw private payload leaked!
            self.assertNotIn("SUPER_PRIVATE_BODY", json.dumps(ctx))
            self.assertNotIn("top-secret", json.dumps(ctx))
        finally:
            store.close()

    # ------------------------------------------------------------------
    # 5. Real JS protocol.js Live Socket Handshake & Imposter Test (Node ESM)
    # ------------------------------------------------------------------

    def test_js_protocol_live_socket_handshake_and_imposter_rejection(self) -> None:
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node binary not installed")

        with _LiveServiceHarness(self.root):
            proj_a = str(uuid4())
            proj_b = str(uuid4())
            task_a = str(uuid4())
            service.request(self.root, "project.save", {
                "project_id": proj_a, "id": proj_a, "data": {"title": "JS Alpha", "state": "active"},
                "expected": None, "request_id": f"p-{uuid4()}",
            })
            service.request(self.root, "project.save", {
                "project_id": proj_b, "id": proj_b, "data": {"title": "JS Beta", "state": "active"},
                "expected": None, "request_id": f"p-{uuid4()}",
            })
            service.request(self.root, "task.save", {
                "project_id": proj_a, "id": task_a, "data": {"title": "JS Task", "state": "open", "priority": 2},
                "expected": None, "request_id": f"t-{uuid4()}",
            })

            harness_dir = self.root / "js-harness"
            harness_dir.mkdir(mode=0o700)
            helper_bin = harness_dir / "maven"
            helper_bin.write_text(
                f"#!/bin/sh\nexec {sys.executable!r} -B -m tools.maven.cli \"$@\"\n",
                encoding="utf-8",
            )
            os.chmod(helper_bin, 0o700)

            base = ui._templates_dir() / "mods"
            nx_proto = (base / "maven-nexus" / "protocol.js").read_text(encoding="utf-8")
            (harness_dir / "shim_herdr.mjs").write_text(
                """
import { execFile } from "node:child_process";
import os from "node:os";
export function home() { return os.homedir(); }
export function exec(cmd, args = [], opts = {}) {
  return new Promise((resolve, reject) => {
    execFile(cmd, args, { timeout: opts.timeout || 10000 }, (err, stdout, stderr) => {
      if (err && typeof err.code !== "number") { reject(err); return; }
      resolve({ code: err ? err.code : 0, stdout: String(stdout), stderr: String(stderr) });
    });
  });
}
""",
                encoding="utf-8",
            )
            (harness_dir / "shim_ws.mjs").write_text(
                """
export const WebSocket = {
  connect(url) {
    return new Promise((resolve, reject) => {
      const ws = new globalThis.WebSocket(url);
      const queue = [];
      const waiters = [];
      let closed = false;
      ws.addEventListener("open", () => {
        resolve({
          read() {
            if (queue.length) return Promise.resolve(queue.shift());
            if (closed) return Promise.reject(new Error("WebSocket closed"));
            return new Promise((res, rej) => waiters.push({ res, rej }));
          },
          write(data) {
            ws.send(data);
            return Promise.resolve();
          },
          close() {
            ws.close();
            return Promise.resolve();
          },
        });
      });
      ws.addEventListener("message", (ev) => {
        const data = typeof ev.data === "string" ? ev.data : String(ev.data);
        if (waiters.length) waiters.shift().res(data);
        else queue.push(data);
      });
      ws.addEventListener("close", () => {
        closed = true;
        while (waiters.length) waiters.shift().rej(new Error("WebSocket closed"));
      });
      ws.addEventListener("error", () => {
        if (ws.readyState === globalThis.WebSocket.CONNECTING) reject(new Error("WebSocket connect failed"));
      });
    });
  },
};
""",
                encoding="utf-8",
            )
            patched = (
                nx_proto.replace('from "herdr"', 'from "./shim_herdr.mjs"')
                .replace('from "websocket"', 'from "./shim_ws.mjs"')
                .replace('from "crypto"', 'from "node:crypto"')
            )
            (harness_dir / "nx_protocol.mjs").write_text(patched, encoding="utf-8")

            imp_leaked = {"leaked": False}
            imp_ready = threading.Event()
            imp_port_box = {"port": 0}
            imp_stop = threading.Event()

            def _run_imposter() -> None:
                async def _imp() -> None:
                    async def _h(ws):
                        _hello = json.loads(await ws.recv())
                        await ws.send(json.dumps({
                            "type": "auth.server",
                            "protocol": ui.PROTOCOL_VERSION,
                            "instance_id": ui._ACTIVE_HUBS[self.root].instance_id,
                            "server_secret": "f" * 64,
                        }))
                        try:
                            await asyncio.wait_for(ws.recv(), timeout=0.5)
                            imp_leaked["leaked"] = True
                        except (ConnectionClosed, asyncio.TimeoutError):
                            pass
                    async with ws_serve(_h, "127.0.0.1", 0) as srv:
                        imp_port_box["port"] = srv.sockets[0].getsockname()[1]
                        imp_ready.set()
                        while not imp_stop.is_set():
                            await asyncio.sleep(0.025)
                asyncio.run(_imp())

            imp_thread = threading.Thread(target=_run_imposter, daemon=True)
            imp_thread.start()
            self.assertTrue(imp_ready.wait(timeout=5.0))
            try:
                js_path = harness_dir / "run_js_test.mjs"
                js_path.write_text(
                    f"""
import assert from "node:assert/strict";
import {{ MavenClient }} from "./nx_protocol.mjs";
import {{ exec }} from "./shim_herdr.mjs";

const root = {json.dumps(str(self.root))};
const helperBin = {json.dumps(str(helper_bin))};
const projA = {json.dumps(proj_a)};
const projB = {json.dumps(proj_b)};

const nx = new MavenClient({{ runtimeRoot: root, helperBin }});
await nx.connect(["tasks"]);
assert.equal(nx.isConnected(), true);
const snap = await nx.request("view.snapshot", {{}});
assert.equal(snap.owner_proof, false);
assert.equal(snap.projects.length, 2);
await nx.close();

const comp = new MavenClient({{ runtimeRoot: root, helperBin, projectId: projA }});
await comp.connect();
assert.equal(comp.isConnected(), true);
const tasksA = await comp.request("task.list", {{ project_id: projA }});
assert.equal(tasksA.items.length, 1);
let rejectedCross = false;
try {{
  await comp.request("task.list", {{ project_id: projB }});
}} catch (err) {{
  rejectedCross = String(err.message).toLowerCase().includes("project scope");
}}
assert.equal(rejectedCross, true);
await comp.close();

const impTkt = JSON.parse((await exec(helperBin, ["--root", root, "ui-ticket"])).stdout);
const impClient = new MavenClient({{ runtimeRoot: root, helperBin }});
impClient.fetchTicket = async () => ({{ ...impTkt, url: {json.dumps(f"ws://127.0.0.1:{imp_port_box['port']}/ws")}, port: {imp_port_box['port']} }});
await impClient.connect([]);
assert.equal(impClient.isConnected(), false);
assert.match(String(impClient.lastError), /server secret mismatch/i);
await impClient.close();

console.log("JS_HANDSHAKE_OK");
""",
                    encoding="utf-8",
                )
                res = subprocess.run([node_bin, str(js_path)], env=os.environ.copy(), capture_output=True, text=True, timeout=20)
                self.assertEqual(res.returncode, 0, f"JS handshake test failed:\nstdout={res.stdout}\nstderr={res.stderr}")
                self.assertIn("JS_HANDSHAKE_OK", res.stdout)
                self.assertFalse(imp_leaked["leaked"])
            finally:
                imp_stop.set()
                imp_thread.join(timeout=5.0)


            # 4. Current conversation actions over the actual disposable UI socket.
            try:
                import maven_nexus as _nh  # type: ignore[import-not-found]
                from maven_nexus import vault as _vm
                js_ui_root = self.root / "js-ui-live"
                js_ui_root.mkdir(mode=0o700)
                s_js = Store(js_ui_root)
                try:
                    s_js.put(proj_a, "project", proj_a, {"title": "JS Alpha", "state": "active"}, expected=None, request_id=f"jp-{uuid4()}")
                    s_js.put(proj_a, "task", task_a, {"title": "JS Task", "state": "open", "priority": 2}, expected=None, request_id=f"jt-{uuid4()}")
                    seed_nexus(s_js, str(uuid4()), Path(self.enterContext(tempfile.TemporaryDirectory())).resolve())
                    _vm.handle(s_js, "vault.source_upsert", {"source": "gmail:js@example.org", "enabled": True})
                    _vm.handle(s_js, "vault.write", {
                        "source": "gmail:js@example.org", "expected_revision": 0, "cursor": {"h": "1"},
                        "items": [
                            {"id": f"jm-{i}", "deleted": False, "subject": f"JS Msg {i}", "sender": "a@example.org", "received_at": f"2026-12-22T08:0{i}:00Z", "labels": ["INBOX"], "body": f"Body {i}"}
                            for i in range(1, 5)
                        ],
                    })
                finally:
                    s_js.close()
                with _LiveServiceHarness(js_ui_root, extensions=_reviewer_without_background(_nh.adapters())):
                    # Exercise the real foreground process and socket check, stopping before 1Password.
                    probe = harness_dir / "python"
                    probe.write_text(f"""#!{sys.executable}
from pathlib import Path
import sys
from tools.maven import secret_consumers
from maven_nexus import vault
root, instance, source, revision = sys.argv[-4:]
with secret_consumers._installation(Path(root), instance=instance) as store:
    row = store.get(vault.VAULT_PROJECT, 'vault_source', source)
    assert row['revision'] == revision
    print('cancelled')
""", encoding="utf-8")
                    probe.chmod(0o700)
                    nx_main_src = (base / "maven-nexus" / "main.js").read_text(encoding="utf-8")
                    nx_views_src = (base / "maven-nexus" / "views.js").read_text(encoding="utf-8")
                    (harness_dir / "shim_kit.mjs").write_text(
                        "export class View {}\nexport function div() { return {}; }\nexport { div as image };\n", encoding="utf-8"
                    )
                    (harness_dir / "shim_base.mjs").write_text(
                        """
export function h_flex() { return {}; }
export function v_flex() { return {}; }
export const ScrollHandle = { new: () => ({scroll_to_item() {}}) }, Scrollbar = {};
export const Input = { new: () => ({}) };
export const InputState = { new: (o = {}) => ({ _v: o.value || "", value() { return this._v; }, set_value(v) { this._v = v; }, on() {}, release() {} }) };
""",
                        encoding="utf-8",
                    )
                    (harness_dir / "shim_herdr_ui.mjs").write_text(
                        """
export { exec, home } from "./shim_herdr.mjs";
export function checking() { return true; }
export function agents() { return globalThis.testAgents || []; }
export function spaces() { return globalThis.testSpaces || []; }
export function focused() { return globalThis.testFocused || null; }
export function machines() { return globalThis.testMachines || []; }
export function panes() { return globalThis.testPanes || []; }
export function layout() { return globalThis.testLayout || {}; }
export function layoutOptions() { return {}; }
export function props() { return globalThis.testProps || {}; }
export function run(op,args) { globalThis.testCommands?.push([op,args]); }
export function theme() { return {}; }
export function window() { return { visible: globalThis.visible !== false }; }
const _shared = new Map();
export function shared(k) { return _shared.get(k); }
export function setShared(k, v) { _shared.set(k, v); }
export function nextCommand() { return new Promise(() => {}); }
""",
                        encoding="utf-8",
                    )
                    (harness_dir / "views.mjs").write_text(
                        nx_views_src.replace('from "gpui-kit"', 'from "./shim_kit.mjs"').replace('from "gpui-base"', 'from "./shim_base.mjs"'),
                        encoding="utf-8",
                    )
                    (harness_dir / "main.mjs").write_text(
                        nx_main_src.replace('from "gpui-kit"', 'from "./shim_kit.mjs"')
                        .replace('from "gpui-base"', 'from "./shim_base.mjs"')
                        .replace('from "herdr"', 'from "./shim_herdr_ui.mjs"')
                        .replace('from "./protocol.js"', 'from "./nx_protocol.mjs"')
                        .replace('from "./views.js"', 'from "./views.mjs"'),
                        encoding="utf-8",
                    )
                    _detail_modules(harness_dir, "shim_herdr_ui")
                    ui_js_path = harness_dir / "run_ui_methods.mjs"
                    ui_js_path.write_text(
                        f"""
import assert from "node:assert/strict";
import MavenNexus from "./main.mjs";
import {{ setShared }} from "./shim_herdr_ui.mjs";

const root = {json.dumps(str(js_ui_root))};
const helperBin = {json.dumps(str(helper_bin))};
const projA = {json.dumps(proj_a)};
const taskA = {json.dumps(task_a)};

const pending = [];
const cx = {{
  focus_handle: () => ({{ focus() {{}} }}),
  notify: () => {{}},
  spawn: (fn) => {{ const p = Promise.resolve().then(() => fn(cx)); pending.push(p); return p; }},
  timer: {{ every: () => {{}} }},
}};
const drain = async () => {{ while (pending.length) await pending.shift(); }};

const view = new MavenNexus();
view.init({{}}, cx);
view.client.runtimeRoot = root;
view.client.helperBin = helperBin;
await view.client.connect(["tasks", "inbox"]);
assert.equal(view.client.isConnected(), true);

const operations = [];
const request = view.client.request.bind(view.client);
view.client.request = (op, args) => {{ operations.push([op, args]); return request(op, args); }};
setShared("maven.nexus.activity", "inbox");
view.inboxPageSize = 2;
await view.loadInbox();
assert.deepEqual(operations.map(([op]) => op), ["collect.sources","inbox.list"]);
view.sourceSettings(cx);
view.sourceLabelInput.set_value("Updated label");
view.saveSource(cx);
await drain();
assert.equal(view.inbox.meta.label, "Updated label");
assert.equal(operations[2][0], "collect.configure");
assert.ok(!("enabled" in operations[2][1]));
assert.equal(view.inbox.source, "gmail:js@example.org");
assert.equal(view.inbox.pagination.total_pages, 2);
view.inbox.meta.can_connect = true;
view.sourceSettings(cx);
view.sourceLabelInput.set_value("Unsent label");
view.connectGmail(cx);
view.connectGmail(cx);
await drain();
assert.match(view.inbox.notice, /Connection cancelled/);
assert.equal(operations.filter(([op]) => op === "system.status").length, 1);
assert.ok(!operations.some(([op]) => op === "collect.sync"));
assert.equal(view.sourceLabelInput.value(), "Unsent label");
assert.ok(view.inbox.settings);
view.sourceSettings(cx);
view.inbox.notice = "";
view.toggleInboxRow(null, cx);
assert.equal(view.inbox.checked.size, 2);
const [held, plain] = view.inbox.rows;
view.inbox.checked.clear();
held.withheld = true;
view.toggleInboxRow(held, cx);
assert.equal(view.inbox.checked.size, 0);
view.toggleInboxRow(null, cx);
assert.deepEqual([...view.inbox.checked.keys()], [plain.key]);
view.queryInbox(cx, 2);
await drain();
assert.equal(view.inbox.checked.size, 0);
const [open, checked] = view.inbox.rows;
view.toggleInboxRow(checked, cx);
operations.length = 0;
view.openDetail("inbox", open, cx);
await drain();
assert.deepEqual(operations, [["inbox.get", {{source:open.source, key:open.key, row_revision:open.row_revision}}]]);
assert.equal(view.detail.messages[0].id, open.refs[0].id);
const openRow = view.detail;
const folderDraft = view.detailFolderInput;
folderDraft._v = "Unsent folder choice";
view.snapshot = {{projects: [{{id: projA}}]}};
globalThis.testSpaces = [{{id:"space", machine:null}}];
globalThis.testFocused = {{terminal:"one", space:"space", pane:"p", tab:"1", cwd:"/other"}};
const track = view.client.request;
view.client.request = (op, args) => op === "ui.workspace.resolve"
  ? Promise.resolve({{status:"matched", project_id:projA}}) : track(op,args);
view._follow(cx);
await drain();
assert.equal(view.selectedProjectId, projA);
assert.equal(view.detail, openRow);
assert.equal(view.detailFolderInput.value(), "Unsent folder choice");
globalThis.testFocused = null;
view.client.request = track;
operations.length = 0;
globalThis.testCommands = [];
view.addToReviewer(cx, openRow);
await drain();
assert.deepEqual(operations, [["reviewer.add", {{source:open.source, targets:[{{key:open.key, row_revision:open.row_revision}}]}}]]);
assert.equal(openRow.notice, "1 added to Inbox Reviewer.");
assert.equal(view.reviewer.waiting, 1);
assert.deepEqual(globalThis.testCommands, []);
const problem = {{status:"failed", detail:"The reviewer did not start.", changed:0, restricted:0}};
view.reviewerDismissed = "Inbox Reviewer: The reviewer did not start.";
for (const [status, kept] of [[problem, true], [{{...problem, status:"idle", detail:""}}, false]]) {{
  view.client.request = async () => status;
  view.pollReviewer(cx);
  await drain();
  assert.equal(Boolean(view.reviewerDismissed), kept);
}}
view.client.request = track;
operations.length = 0;
view.inboxAction({{read_state:"read"}}, cx, openRow);
await drain();
assert.equal(view.detail, null, view.statusNotice);
assert.deepEqual(operations[0][1].targets, [{{key:open.key, row_revision:open.row_revision}}]);
assert.deepEqual([...view.inbox.checked.keys()], [checked.key]);
assert.equal(view.inbox.rows[0].queued, true);
view.openDetail("inbox", view.inbox.rows[0], cx);
await drain();
view.inboxAction(null, cx, view.detail);
await drain();
assert.deepEqual(view.detail.preview.effects.map(e => e.row_key), [open.key]);
view.closeDetail(cx);
const calls = operations.length;
view.inboxAction({{read_state:"unread"}}, cx, openRow);
await drain();
assert.equal(operations.length, calls);
view.addToReviewer(cx);
await drain();
assert.deepEqual(operations.at(-1)[1].targets.map(t => t.key), [checked.key]);
assert.equal(view.inbox.notice, "1 added to Inbox Reviewer.");
assert.equal(view.reviewer.waiting, 2);
view.inboxQueryInput.set_value("JS Msg 4");
view.queryInbox(cx);
await drain();
assert.equal(view.inbox.checked.size, 0);
assert.deepEqual(view.inbox.rows.map(r => r.title), ["JS Msg 4"]);
view.inboxQueryInput.set_value("");
view.queryInbox(cx, 1, "queued");
await drain();
assert.deepEqual(view.inbox.rows.map(r => r.key), [open.key]);
view.toggleInboxRow(null, cx);
view.inboxAction({{action:"none", read_state:null}}, cx);
await drain();
assert.equal(view.inbox.rows.length, 0);
assert.equal(view.inbox.queuedCount, 0);
assert.ok(!operations.some(([op]) => op === "collect.sync"));

const primary = {{...view.inbox.meta, local:false, enabled:true, supported:true, can_sync:true, hold:null,
                  routing_conflict:true, schedule_hold:"Conflicting timers"}};
const secondary = {{...primary, source:"slack:other", account:"other", provider:"slack", enabled:false, can_sync:false}};
const catalog = [primary, secondary];
const stored = {{...open, key:"current"}};
const pageOf = row => ({{source:row.source, rows:[row], pagination:{{page:1,total_pages:1}}, queued_count:0}});
let resolveFirst;
let syncs = 0, progress = 0;
view.client.request = async (op, args) => {{
  if (op === "collect.sources") return {{sources:[...catalog]}};
  if (op === "collect.sync") {{
    assert.equal(args.source, primary.source);
    assert.equal(args.expected, primary.revision);
    assert.deepEqual(Object.keys(args).sort(), ["expected","request_id","source"]);
    syncs++;
    return {{source:primary.source, status:"running"}};
  }}
  if (op === "collect.progress") {{
    progress++;
    return {{source:args.source, status:"partial", reason:"One gap"}};
  }}
  if (op === "inbox.list") return pageOf({{...stored, source:args.source}});
  throw Error("Unexpected operation " + op);
}};
await view.loadInbox();
view.syncSource(cx);
view.syncSource(cx);
await drain();
assert.ok(view.inbox.pollAt);
assert.equal(syncs, 1);
view.inbox.notice = "Project linked locally.";
view.syncSource(cx, true);
assert.equal(view.inbox.busy, false);
await drain();
assert.equal(progress, 1);
assert.match(view.inbox.syncNotice, /partial.*One gap/i);
assert.equal(view.inbox.notice, "Project linked locally.");
assert.equal(view.inbox.rows[0].key, "current");
const normal = view.client.request;
view.client.request = async (op,args) => op === "collect.sync"
  ? {{ source:args.source, status:"already_running" }} : normal(op,args);
view.syncSource(cx);
await drain();
assert.match(view.inbox.syncNotice, /already running/);
assert.ok(view.inbox.pollAt);
view.syncSource(cx, true);
await drain();
assert.equal(progress, 2);
assert.equal(view.inbox.pollAt, undefined);
assert.match(view.inbox.syncNotice, /partial/);
view.client.request = async (op,args) => op === "collect.sync"
  ? {{ source:args.source, status:"complete", changes:{{new:3,changed:1,deleted:0,gaps:0}} }} : normal(op,args);
view.syncSource(cx);
await drain();
assert.match(view.inbox.syncNotice, /3 new · 1 changed/);
assert.doesNotMatch(view.inbox.syncNotice, /gaps/);
view.client.request = async (op,args) => op === "collect.sync"
  ? {{ source:args.source, status:"complete", changes:{{new:0,changed:0,deleted:0,gaps:2}} }} : normal(op,args);
view.syncSource(cx);
await drain();
assert.equal(view.inbox.syncNotice, "Sync complete. No message changes. Coverage gaps this sync: 2.");
view.client.request = async (op,args) => op === "collect.sync"
  ? {{ source:args.source, status:"failed", reason:"Sign-in required", changes:{{new:0,changed:0,deleted:0,gaps:1}} }} : normal(op,args);
view.syncSource(cx);
await drain();
assert.match(view.inbox.syncNotice, /Sync failed.*Sign-in required/);
assert.doesNotMatch(view.inbox.syncNotice, /No message changes/);

view.sourceSettings(cx);
const changed = {{...primary, revision:"updated", label:"Other editor"}};
let config;
view.client.request = async (op,args) => {{
  if (op === "collect.sources") return {{sources:[changed,secondary]}};
  if (op === "collect.configure") {{
    config = args;
    return {{sources:[{{...changed,label:args.label}},secondary]}};
  }}
  return normal(op,args);
}};
view.refreshSnapshot(cx);
await drain();
assert.equal(view.sourceLabelInput.value(), "Other editor");
view.sourceLabelInput.set_value("Changed locally");
view.inbox.settings.enabled = false;
view.saveSource(cx);
await drain();
assert.equal(config.enabled, false);
assert.equal(config.expected, "updated");
assert.equal(config.label, "Changed locally");
view.sourceSettings(cx);
view.sourceLabelInput.set_value("Draft");
view.client.request = normal;
view.refreshSnapshot(cx);
await drain();
assert.equal(view.sourceLabelInput.value(), "Draft");
assert.equal(view.inbox.settings.original.revision, "updated");
view.saveSource(cx);
await drain();
assert.match(view.inbox.notice, /Cancel and reopen/);
view.sourceSettings(cx);
view.client.request = async (op,args) => {{ if (op === "inbox.list") throw Error("not safe to render"); return normal(op,args); }};
await view.loadInbox();
assert.equal(view.inbox.rows[0].key, "current");
assert.ok(view.inbox.error && !view.inbox.error.includes("not safe"));
view.client.request = normal;
view.refreshSnapshot(cx);
await drain();
assert.equal(view.inbox.error, "");
view.client.request = (op,args) => op === "inbox.list" ? new Promise(resolve => {{resolveFirst = resolve;}}) : normal(op,args);
const delayed = view.loadInbox({{sources:catalog}});
view.client.request = normal;
view.chooseSource(secondary, cx);
await drain();
view.syncSource(cx);
await drain();
assert.equal(syncs, 1);
assert.equal(view.inbox.rows[0].source, secondary.source);
const freshPrimary = {{...primary, label:"Latest account label"}};
catalog[0] = freshPrimary;
view.chooseSource(primary, cx);
await drain();
resolveFirst(pageOf({{...stored, key:"stale"}}));
await delayed;
assert.equal(view.inbox.rows[0].key, "current");
assert.equal(view.inbox.source, primary.source);
assert.equal(view.inbox.meta.label, "Latest account label");
view.inbox.meta.local = true;
view.inbox.meta.can_sync = false;
view.syncSource(cx);
await drain();
assert.equal(syncs, 1);
view.inbox.meta.can_sync = true;
view.client.scope = "ui.read";
view.syncSource(cx);
await drain();
assert.equal(syncs, 1);
view.client.scope = "ui.read_write";
view.inbox.meta.hold = "Missing connector link";
view.syncSource(cx);
await drain();
assert.equal(syncs, 1);
view.inbox.meta.hold = null;
view.client.request = async (op,args) => {{
  if (op === "collect.sync") throw Error("Source changed. Refresh before syncing.");
  return normal(op,args);
}};
view.syncSource(cx);
await drain();
assert.match(view.inbox.syncNotice, /^Source changed[.]/);
assert.equal(view.inbox.error, "");
let listed = 0, checking = true, last = "2026-01-01T00:00:00Z";
view.client.request = async (op,args) => {{
  if (op === "collect.sources") return {{sources:[{{...freshPrimary, rechecking:checking, last_sync_at:last}}]}};
  if (op === "inbox.list") listed++;
  return normal(op,args);
}};
await view.loadInbox();
assert.ok(view.inbox.meta.rechecking && view.inbox.sourcesAt - Date.now() <= 5000);
checking = false;
listed = 0;
view.refreshSources(cx);
await drain();
assert.equal(view.inbox.meta.rechecking, false);
assert.equal(listed, 0);
last = "2026-01-01T00:15:00Z";
view.refreshSources(cx);
await drain();
assert.equal(listed, 1);
assert.equal(view.inbox.meta.last_sync_at, last);
view.client.request = normal;
await view.loadInbox();
view.client.request = request;
setShared("maven.nexus.activity", "today");

// 3. Focus pin + unpin via focus.save active:false (no deletion)
view.pinFocusTask({{ project_id: projA, id: taskA, data: {{ title: "JS Task" }} }}, cx);
await drain();
assert.equal(view.focusItems.filter(f => f.data?.active !== false).length, 1);
view.unpinFocusTask(view.focusItems[0], cx);
await drain();
assert.equal(view.focusItems.length, 1);
assert.equal(view.focusItems[0].data.active, false);

// Recover the one workspace after an interrupted socket.
await view._loadInitial(cx);
const task = view.snapshot.tasks[0];
const prior = view.client.sessionId;
globalThis.visible = false;
view._tick(cx);
await view.client.request("task.save", {{
  project_id: projA, id: taskA, expected: task.revision, request_id: "resume-task",
  data: {{ ...task.data, title: "Updated while hidden" }}
}});
setShared("maven.nexus.activity", "projects");
await view.client.forceReconnect(["tasks"]);
globalThis.visible = true;
view._tick(cx);
await drain();
assert.notEqual(view.client.sessionId, prior);
assert.equal(view.snapshot.tasks[0].data.title, "Updated while hidden");
await view.close();
console.log("JS_UI_METHODS_OK");
""",
                        encoding="utf-8",
                    )
                    res2 = subprocess.run([node_bin, str(ui_js_path)], env=os.environ.copy(), capture_output=True, text=True, timeout=20)
                    self.assertEqual(res2.returncode, 0, f"Headless JS UI method test failed:\nstdout={res2.stdout}\nstderr={res2.stderr}")
                    self.assertIn("JS_UI_METHODS_OK", res2.stdout)
            except ImportError:
                pass

    # ------------------------------------------------------------------
    # 6. Machines/Transport Health, Inventory, Activity/Undo, Settings,
    #    Project Scope Guards & Disposable GPUI Spec Render
    # ------------------------------------------------------------------

    def test_machines_transport_inventory_activity_undo_settings_and_gpui_render(self) -> None:
        proj_a = str(uuid4())
        proj_b = str(uuid4())
        task_a = str(uuid4())
        captured: dict = {}

        with _LiveServiceHarness(self.root):
            service.request(self.root, "project.save", {
                "project_id": proj_a, "id": proj_a, "data": {"title": "Ops Alpha", "state": "active"},
                "expected": None, "request_id": f"pa-{uuid4()}",
            })
            service.request(self.root, "project.save", {
                "project_id": proj_b, "id": proj_b, "data": {"title": "Ops Beta", "state": "active"},
                "expected": None, "request_id": f"pb-{uuid4()}",
            })
            t0 = service.request(self.root, "task.save", {
                "project_id": proj_a, "id": task_a,
                "data": {"title": "Verify transport health", "state": "open", "priority": 1,
                         "added_on": "2020-01-02", "legacy_provenance": {"written_at": "2020-01-04T05:01:02.123456Z"}},
                "expected": None, "request_id": f"t0-{uuid4()}",
            })
            t1_req = f"t1-{uuid4()}"
            service.request(self.root, "task.save", {
                "project_id": proj_a, "id": task_a,
                "data": {"title": "Verify transport health v2", "state": "in_progress", "priority": 1},
                "expected": t0["revision"], "request_id": t1_req,
            })

            # Seed an inventory asset directly in Store so project/global inventory views have real data
            s_inv = Store(self.root)
            try:
                from tools.maven import inventory as inv_mod
                s_inv.put(proj_a, 'vault_message_version', 'v', dict(archived_at='2020-01-04T01:02:03.333222Z',
                          received_at='2019-01-01T00:00:00Z'), expected=None, request_id='archive')
                s_inv.put(proj_a, 'vault_checkpoint', 'cp', dict(updated_at='2020-01-04T01:02:03.444111Z'),
                          expected=None, request_id='checkpoint')
                for key, device, detached in (("local", s_inv.device_id, False), ("other", str(uuid4()), False),
                                              ("former", s_inv.device_id, True)):
                    s_inv.put(proj_b, "workspace", key, dict(project_id=proj_b, device_id=device,
                              path="/sample/" + key, detached=detached), expected=None, request_id="workspace-" + key)
                for n in range(37):
                    s_inv.put(proj_b, "knowledge", str(n), dict(title=f"Reference {n}", body="Runbook for Beta",
                              status="accepted"), expected=None, request_id=f"note-{n}")
                asset_dir = self.root / "dummy-assets"
                asset_dir.mkdir(mode=0o700)
                sample_doc = asset_dir / "architecture.md"
                sample_doc.write_text("# Architecture\n", encoding="utf-8")
                loc = inv_mod.handle(s_inv, "inventory.location.register", {
                    "project_id": proj_a,
                    "location_type": "local_dir",
                    "path_or_uri": str(asset_dir),
                    "machine_id": s_inv.device_id,
                })
                inv_mod.handle(s_inv, "inventory.asset.upsert", {
                    "project_id": proj_a,
                    "name": "architecture.md",
                    "asset_type": "document",
                    "locations": [{
                        "location_id": loc["location_id"],
                        "machine_id": s_inv.device_id,
                        "path_or_uri": str(sample_doc),
                        "available": True,
                    }],
                })
            finally:
                s_inv.close()

            async def _ops_flow() -> None:
                tkt_nx = service.request(self.root, "ui.ticket", {})
                tkt_comp = service.request(self.root, "ui.ticket", {"scope": "ui.project", "project_id": proj_a})

                async with ws_connect(tkt_nx["url"]) as ws_nx, ws_connect(tkt_comp["url"]) as ws_comp:
                    await _auth_client(ws_nx, tkt_nx)
                    await _auth_client(ws_comp, tkt_comp)

                    # 1. Machines & Transport Health
                    ml = await _rpc(ws_nx, {"type": "req", "id": "m1", "op": "machine.list", "args": {}})
                    self.assertTrue(ml["ok"], f"machine.list failed: {ml}")
                    self.assertEqual(len(ml["result"]["items"]), 1)
                    local_dev = ml["result"]["items"][0]["device_id"]

                    mh = await _rpc(ws_nx, {"type": "req", "id": "m2", "op": "machine.health", "args": {"device_id": local_dev}})
                    self.assertTrue(mh["ok"], f"machine.health failed: {mh}")
                    self.assertTrue(mh["result"]["local"])

                    md = await _rpc(ws_nx, {"type": "req", "id": "m3", "op": "machine.diagnose", "args": {"device_id": local_dev}})
                    self.assertTrue(md["ok"], f"machine.diagnose failed: {md}")
                    self.assertIn("checks", md["result"])

                    ps = await _rpc(ws_nx, {"type": "req", "id": "m4", "op": "peer.status", "args": {}})
                    self.assertTrue(ps["ok"], f"peer.status failed: {ps}")
                    self.assertEqual(ps["result"]["device_id"], local_dev)

                    ms = await _rpc(ws_nx, {"type": "req", "id": "m5", "op": "machine.status", "args": {}})
                    self.assertTrue(ms["ok"], f"machine.status failed: {ms}")

                    # 2. Knowledge & Inventory
                    ks = await _rpc(ws_nx, {
                        "type": "req", "id": "k1", "op": "knowledge.save",
                        "args": {
                            "project_id": proj_a, "id": "know-1",
                            "data": {"title": "Runbook Note", "body": "Verify peer routes before sync.", "status": "proposed",
                                     "legacy_provenance": {"written_at": "2020-01-05T05:01:02.654321Z"}},
                            "expected": None, "request_id": f"kn-{uuid4()}",
                        },
                    })
                    self.assertTrue(ks["ok"], f"knowledge.save failed: {ks}")

                    kl = await _rpc(ws_nx, {"type": "req", "id": "k2", "op": "knowledge.list", "args": {"project_id": proj_a}})
                    self.assertTrue(kl["ok"])
                    self.assertEqual(len(kl["result"]["items"]), 1)
                    self.assertEqual(kl["result"]["items"][0]["legacy_written_at"], "2020-01-05T05:01:02.654321Z")

                    ig = await _rpc(ws_nx, {"type": "req", "id": "i1", "op": "inventory.global.view", "args": {}})
                    self.assertTrue(ig["ok"])
                    self.assertEqual(ig["result"]["unique_asset_count"], 1)
                    self.assertEqual(ig["result"]["inventoried_project_count"], 1)
                    self.assertEqual(ig["result"]["project_count"], 2)
                    empty = await _rpc(ws_nx, {"type": "req", "id": "empty", "op": "inventory.project.view",
                                               "args": {"project_id": proj_b}})
                    self.assertFalse(empty["result"]["folderless"])
                    self.assertEqual(empty["result"]["coverage"]["status"], "not_inventoried")
                    self.assertEqual(empty["result"]["assets"], [])
                    self.assertEqual(empty["result"]["locations"], [])

                    ip = await _rpc(ws_nx, {"type": "req", "id": "i2", "op": "inventory.project.view", "args": {"project_id": proj_a}})
                    self.assertTrue(ip["ok"])
                    self.assertEqual(len(ip["result"]["assets"]), 1)

                    ih = await _rpc(ws_nx, {"type": "req", "id": "i3", "op": "inventory.health", "args": {}})
                    self.assertTrue(ih["ok"])

                    # 3. Activity & Undo (wire MUST reject undo apply with 'preview' token!)
                    ch = await _rpc(ws_nx, {"type": "req", "id": "a1", "op": "changes.read", "args": {"sequence": 0, "wait": 0}})
                    self.assertTrue(ch["ok"])
                    self.assertGreaterEqual(len(ch["result"]["items"]), 3)
                    for change in ch["result"]["items"]:
                        if change["kind"] in ("vault_message_version", "vault_checkpoint"):
                            self.assertIsNone(change["updated_at"])
                            self.assertTrue(change["recorded_at"])

                    th = await _rpc(ws_nx, {"type": "req", "id": "a2", "op": "task.history", "args": {"project_id": proj_a, "id": task_a}})
                    self.assertTrue(th["ok"])
                    self.assertEqual(len(th["result"]["items"]), 2)

                    undo_apply_blocked = await _rpc(ws_nx, {
                        "type": "req", "id": "a3", "op": "activity.undo",
                        "args": {
                            "project_id": proj_a, "kind": "task", "id": task_a,
                            "before": th["result"]["items"][0]["revision"],
                            "after": th["result"]["items"][1]["revision"],
                            "preview": "fake-token",
                            "request_id": f"u-{uuid4()}",
                        },
                    })
                    self.assertFalse(undo_apply_blocked["ok"])
                    self.assertEqual(undo_apply_blocked["error"]["code"], "owner_review_required")

                    op_look = await _rpc(ws_nx, {"type": "req", "id": "a4", "op": "operation.lookup", "args": {"request_id": t1_req}})
                    self.assertTrue(op_look["ok"])
                    self.assertEqual(op_look["result"]["status"], "saved_here")

                    # 4. Settings & Read-only Security/Catalog Status
                    sk = await _rpc(ws_nx, {"type": "req", "id": "s1", "op": "skill.list", "args": {}})
                    rl = await _rpc(ws_nx, {"type": "req", "id": "s2", "op": "rule.list", "args": {}})
                    ra = await _rpc(ws_nx, {"type": "req", "id": "s3", "op": "recovery.authority.status", "args": {}})
                    ss = await _rpc(ws_nx, {"type": "req", "id": "s4", "op": "secret.os_store.status", "args": {}})
                    ti = await _rpc(ws_nx, {"type": "req", "id": "s5", "op": "ui.templates.info", "args": {"kind": "all"}})
                    self.assertTrue(all(r["ok"] for r in (sk, rl, ra, ss, ti)))

                    pref_ok = await _rpc(ws_nx, {
                        "type": "req", "id": "s6", "op": "ui.state.save",
                        "args": {"view_id": "nexus", "filters": {"inboxPageSize": 25, "calHideMirrors": False}},
                    })
                    self.assertTrue(pref_ok["ok"])
                    pref_bad = await _rpc(ws_nx, {
                        "type": "req", "id": "s7", "op": "ui.state.save",
                        "args": {"view_id": "nexus", "filters": {"api_key": "nope"}},
                    })
                    self.assertFalse(pref_bad["ok"])

                    async def set_access(**args):
                        return await _rpc(ws_nx, {"type": "req", "id": str(uuid4()), "op": "secret.access.set",
                                                  "args": dict(args, request_id=str(uuid4()))})

                    initial = await _rpc(ws_nx, {"type": "req", "id": "s8", "op": "secret.access.get", "args": {}})
                    unset = {"mode": "unconfigured", "vault_id": None}
                    self.assertEqual(initial["result"], unset)
                    self.assertFalse((await set_access(mode="service", expected=unset))["ok"])
                    paused = (await set_access(mode="disabled", expected=unset))["result"]
                    self.assertEqual(paused, {"mode": "disabled", "vault_id": None})
                    self.assertFalse((await set_access(mode="service", expected=paused))["ok"])

                    # Simulate local CLI provisioning; the UI can only pause or resume the same vault.
                    active = dict(mode="service", vault_id="a" * 26)
                    store = Store(self.root)
                    try:
                        secrets.handle(store, "secret.config.set", dict(default_mode="1password",
                                       os_backend=secrets._service_backend(), unattended_enabled=True))
                        secrets._set_local_config_key(store, "1password_access", active, secrets._now_iso())
                    finally:
                        store.close()
                    self.assertFalse((await set_access(mode="disabled"))["ok"])
                    for extra in ({"vault_id": "b" * 26}, {"vaults": []}, {"token": "fixture"}):
                        self.assertFalse((await set_access(mode="disabled", expected=active, **extra))["ok"])
                    other = dict(active, vault_id="b" * 26)
                    self.assertFalse((await set_access(mode="disabled", expected=other))["ok"])
                    disabled = (await set_access(mode="disabled", expected=active))["result"]
                    self.assertEqual(disabled, dict(active, mode="disabled"))
                    self.assertFalse((await set_access(mode="service", expected=disabled, vault_id=other["vault_id"]))["ok"])
                    self.assertEqual((await set_access(mode="service", expected=disabled))["result"], active)

                    read = service.request(self.root, "ui.ticket", {"scope": "ui.read"})
                    async with ws_connect(read["url"]) as ws_read:
                        await _auth_client(ws_read, read)
                        denied = await _rpc(ws_read, {"type": "req", "id": "readonly", "op": "secret.access.set",
                                                      "args": dict(mode="disabled", expected=active, request_id=str(uuid4()))})
                        self.assertEqual(denied["error"]["code"], "read_only_scope")

                    # 5. Project scope guards
                    c_know_ok = await _rpc(ws_comp, {"type": "req", "id": "c1", "op": "knowledge.list", "args": {"project_id": proj_a}})
                    self.assertTrue(c_know_ok["ok"])
                    c_inv_ok = await _rpc(ws_comp, {"type": "req", "id": "c2", "op": "inventory.project.view", "args": {"project_id": proj_a}})
                    self.assertTrue(c_inv_ok["ok"])
                    for bad_op, bad_args in (
                        ("knowledge.list", {"project_id": proj_b}),
                        ("ui.workspace.resolve", {"terminal": "t1", "cwd": "/sample/local", "machine": None}),
                        ("discussion.sessions", {"project_id": proj_b, "projects": [proj_b]}),
                        ("discussion.start", {"id": str(uuid4()), "items": []}),
                        ("changes.read", {"sequence": 0}),
                        ("inventory.project.view", {"project_id": proj_b}),
                        ("inventory.global.view", {}),
                        ("machine.list", {}),
                        ("peer.status", {}),
                        ("secret.os_store.status", {}),
                        ("secret.access.get", {}),
                        ("secret.access.set", {"mode": "disabled", "expected": active, "request_id": str(uuid4())}),
                    ):
                        bad_res = await _rpc(ws_comp, {"type": "req", "id": f"cb-{bad_op}", "op": bad_op, "args": bad_args})
                        self.assertFalse(bad_res["ok"], f"Project ticket must not execute {bad_op} with {bad_args}")
                        self.assertEqual(bad_res["error"]["code"], "scope_violation")

                    snap = await _rpc(ws_nx, {"type": "req", "id": "sn", "op": "view.snapshot", "args": {}})
                    captured.update({
                        "snapshot": snap["result"],
                        "machine_list": ml["result"]["items"],
                        "machine_health": mh["result"],
                        "machine_diagnose": md["result"],
                        "machine_status": ms["result"],
                        "peer_status": ps["result"],
                        "knowledge_list": kl["result"]["items"],
                        "inventory_global": ig["result"],
                        "inventory_project": ip["result"],
                        "empty_inventory": empty["result"],
                        "inventory_health": ih["result"],
                        "changes": ch["result"]["items"],
                        "task_history": th["result"]["items"],
                        "task_target": {"project_id": proj_a, "kind": "task", "id": task_a},
                        "policies": [unset, paused, active, disabled],
                        "settings_data": {
                            "skills": sk["result"].get("items", []),
                            "rules": rl["result"].get("items", []),
                            "recoveryAuthority": ra["result"],
                            "secretStoreStatus": ss["result"],
                            "templatesInfo": ti["result"],
                        },
                    })

            asyncio.run(_ops_flow())

        # Render the workspace through isolated HERDR_APP_HOME herdr-app check --print-spec
        herdr_bin = shutil.which("herdr-app")
        if herdr_bin is None:
            self.skipTest("herdr-app binary not installed")

        info = ui._templates_info("all")
        iso_home = self.root / "herdr-ops-spec"
        shutil.copytree(Path(info["base_dir"]) / "mods", iso_home / "mods")
        shutil.copytree(Path(info["base_dir"]) / "layouts", iso_home / "layouts")
        shutil.copytree(Path(info["base_dir"]) / "themes", iso_home / "themes")
        env = {**os.environ, "HERDR_APP_HOME": str(iso_home)}

        nx_dir = iso_home / "mods" / "maven-nexus"
        (nx_dir / "main.js").rename(nx_dir / "orig_main.js")
        (nx_dir / "main.js").write_text(
            f"""
import {{ View }} from "gpui-kit";
import {{ v_flex }} from "gpui-base";
import {{ theme }} from "herdr";
import MavenNexus from "./orig_main.js";
import {{
  densityMetrics,
  renderProjectPicker,
  renderKnowledgeView,
  renderInventoryView,
  renderMachinesView,
  renderActivityView,
  renderSettingsView,
}} from "./views.js";

const DATA = {json.dumps(captured)};

export default class OpsSpecCheck extends View {{
  init(p, cx) {{
    this.nx = new MavenNexus();
    this.nx.init(p, cx);
    this.nx.snapshot = DATA.snapshot;
    this.nx.selectedProjectId = DATA.task_target.project_id;
    this.nx.machineList = DATA.machine_list;
    this.nx.selectedMachineId = DATA.machine_list[0].device_id;
    this.nx.machineHealth = DATA.machine_health;
    this.nx.machineDiagnose = DATA.machine_diagnose;
    this.nx.machineLocalStatus = DATA.machine_status;
    this.nx.peerStatus = DATA.peer_status;
    this.nx.projectView = {{ activity: "knowledge", pid: this.nx.selectedProjectId, session: this.nx.client.sessionId, items: DATA.knowledge_list }};
    this.nx.inventoryHealth = DATA.inventory_health;
    this.nx.recentChanges = DATA.changes;
    this.nx.historyTarget = DATA.task_target;
    this.nx.recordHistory = DATA.task_history;
    this.nx.undoPreview = {{
      ...DATA.task_target,
      before: DATA.task_history[0].revision,
      after: DATA.task_history[1].revision,
      expected: DATA.task_history[1].revision,
      restore: ["state", "title"],
      held: [],
      preview: "abc123def4567890",
    }};
    this.nx.settingsData = DATA.settings_data;
    this.nx.client.isConnected = () => true;
    this.nx.togglePicker("scope", cx);
  }}
  render() {{
    const t = theme();
    const m = densityMetrics("comfortable");
    const inventory = inv => {{
      const model = Object.create(this.nx);
      model.selectedProjectId = inv.project_id;
      model.projectView = {{ activity: "inventory", pid: inv.project_id, session: model.client.sessionId,
                             inventory: inv, global: DATA.inventory_global }};
      return v_flex().child(renderProjectPicker(model, t, m, "inventory")).child(renderInventoryView(model, t, m));
    }};
    return v_flex().size_full()
      .child(renderKnowledgeView(this.nx, t, m))
      .child(inventory(DATA.inventory_project))
      .child(inventory(DATA.empty_inventory))
      .child(renderMachinesView(this.nx, t, m))
      .child(renderActivityView(this.nx, t, m))
      .children(DATA.policies.map(policy => {{
        const model = Object.create(this.nx);
        model.access = {{ session: model.client.sessionId, policy }};
        return renderSettingsView(model, t, m, {{ density: "comfortable", sidebar_button: "rail" }});
      }}));
  }}
}}
""",
            encoding="utf-8",
        )
        spec_res = subprocess.run([herdr_bin, "check", str(nx_dir), "--print-spec"], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(spec_res.returncode, 0, f"ops spec check failed:\n{spec_res.stdout}\n{spec_res.stderr}")
        spec = spec_res.stdout
        for needle in (
            "GLOBAL INVENTORY & PROTECTION",
            "1 of 2 projects inventoried",
            "Ops Beta",
            "All projects",
            *(f"{w['machine_name']} · {w['path']}" for w in captured["snapshot"]["workspaces"]),
            "Not inventoried",
            "architecture.md",
            "Runbook Note",
            "ENROLLED MACHINES",
            "DIAGNOSTICS (READ-ONLY)",
            "PEER TRANSPORT & REPLICATION",
            "UNDO PREVIEW ONLY",
            "maven --root <data-directory> call activity.undo",
            "REVISION HISTORY",
            "Legacy write ",
            ".123456 UTC",
            ".654321 UTC",
            "Version archived ",
            ".333222 UTC",
            "Checkpoint updated ",
            ".444111 UTC",
            "Authored ",
            "Recorded here ",
            "RECENT STORE ACTIVITY",
            "RUNTIME CONNECTION",
            "1Password access",
            "Current access: Not configured",
            "maven-secrets access provision --vault-id ID",
            "Current access: Service account",
            "Current access: Disabled",
            "Default vault ID: " + "a" * 26,
            "1Password controls access to each vault.",
            "Cached sessions and work in progress continue.",
            "Disable access",
            "Resume access",
            "WORKSPACE PREFERENCES (LOCAL UI STATE)",
            "SECURITY, RECOVERY & CATALOG (READ-ONLY)",
        ):
            self.assertIn(needle, spec)
        self.assertNotIn("[object Object]", spec)
        self.assertNotIn('{"', spec)
        self.assertNotIn('["', spec)

        self.assertEqual(spec.count("Resume access"), 1)
        self.assertEqual(spec.count("Disable access"), 1)
        self.assertNotIn("/sample/former", spec)
        self.assertNotIn("Inspecting", spec)
        self.assertNotIn("Folderless", spec)

        # Verify headless JS methods for machines, inventory, activity/undo, settings and reconnect.
        node_bin = shutil.which("node")
        if node_bin is not None:
            with _LiveServiceHarness(self.root):
                js_dir = self.root / "js-ops-harness"
                js_dir.mkdir(mode=0o700)
                helper_bin = js_dir / "maven"
                helper_bin.write_text(
                    f"#!/bin/sh\nexec {sys.executable!r} -B -m tools.maven.cli \"$@\"\n",
                    encoding="utf-8",
                )
                os.chmod(helper_bin, 0o700)
                base_mods = ui._templates_dir() / "mods"
                (js_dir / "shim_herdr.mjs").write_text(
                    """
import { execFile } from "node:child_process";
import os from "node:os";
export function home() { return os.homedir(); }
export function exec(cmd, args = [], opts = {}) {
  return new Promise((resolve, reject) => {
    execFile(cmd, args, { timeout: opts.timeout || 10000 }, (err, stdout, stderr) => {
      if (err && typeof err.code !== "number") { reject(err); return; }
      resolve({ code: err ? err.code : 0, stdout: String(stdout), stderr: String(stderr) });
    });
  });
}
export function checking() { return true; }
export function agents() { return globalThis.testAgents || []; }
export function spaces() { return globalThis.testSpaces || []; }
export function focused() { return globalThis.testFocused || null; }
export function machines() { return globalThis.testMachines || []; }
export function panes() { return globalThis.testPanes || []; }
export function layout() { return globalThis.testLayout || {}; }
export function layoutOptions() { return {}; }
export function props() { return globalThis.testProps || {}; }
export function run(op,args) { globalThis.testCommands?.push([op,args]); }
export function theme() { return {}; }
export function window() { return { visible: true }; }
const _shared = new Map();
export function shared(k) { return _shared.get(k); }
export function setShared(k, v) { _shared.set(k, v); }
export function nextCommand() { return new Promise(() => {}); }
""",
                    encoding="utf-8",
                )
                (js_dir / "shim_ws.mjs").write_text(
                    """
export const WebSocket = {
  connect(url) {
    return new Promise((resolve, reject) => {
      const ws = new globalThis.WebSocket(url);
      const queue = [];
      const waiters = [];
      let closed = false;
      ws.addEventListener("open", () => {
        resolve({
          read() {
            if (queue.length) return Promise.resolve(queue.shift());
            if (closed) return Promise.reject(new Error("WebSocket closed"));
            return new Promise((res, rej) => waiters.push({ res, rej }));
          },
          write(data) { ws.send(data); return Promise.resolve(); },
          close() { ws.close(); return Promise.resolve(); },
        });
      });
      ws.addEventListener("message", (ev) => {
        const data = typeof ev.data === "string" ? ev.data : String(ev.data);
        if (waiters.length) waiters.shift().res(data);
        else queue.push(data);
      });
      ws.addEventListener("close", () => {
        closed = true;
        while (waiters.length) waiters.shift().rej(new Error("WebSocket closed"));
      });
      ws.addEventListener("error", () => {
        if (ws.readyState === globalThis.WebSocket.CONNECTING) reject(new Error("WebSocket connect failed"));
      });
    });
  },
};
""",
                    encoding="utf-8",
                )
                (js_dir / "shim_kit.mjs").write_text("export class View {}\nexport function div() { return {}; }\nexport { div as image };\n", encoding="utf-8")
                (js_dir / "shim_base.mjs").write_text(
                    "export function h_flex() { return {}; }\nexport function v_flex() { return {}; }\n"
                    "export const ScrollHandle = { new: () => ({scroll_to_item(){}}) }, Scrollbar = {};\nexport const Input = { new: () => ({}) };\n"
                    "export const InputState = { new: (o = {}) => ({ _v: o.value || '', value() { return this._v; }, on() {}, release() {} }) };\n",
                    encoding="utf-8",
                )
                def _patch(src: str) -> str:
                    return (
                        src.replace('from "herdr"', 'from "./shim_herdr.mjs"')
                        .replace('from "websocket"', 'from "./shim_ws.mjs"')
                        .replace('from "crypto"', 'from "node:crypto"')
                        .replace('from "gpui-kit"', 'from "./shim_kit.mjs"')
                        .replace('from "gpui-base"', 'from "./shim_base.mjs"')
                        .replace('from "./views.js"', 'from "./views.mjs"')
                    )
                (js_dir / "nx_protocol.mjs").write_text(_patch((base_mods / "maven-nexus" / "protocol.js").read_text(encoding="utf-8")), encoding="utf-8")
                (js_dir / "views.mjs").write_text(_patch((base_mods / "maven-nexus" / "views.js").read_text(encoding="utf-8")), encoding="utf-8")
                _detail_modules(js_dir)
                (js_dir / "main.mjs").write_text(
                    _patch((base_mods / "maven-nexus" / "main.js").read_text(encoding="utf-8")).replace('from "./protocol.js"', 'from "./nx_protocol.mjs"'),
                    encoding="utf-8",
                )
                runner = js_dir / "run_ops.mjs"
                runner.write_text(
                    f"""
import assert from "node:assert/strict";
import MavenNexus from "./main.mjs";
import {{ arrive, beginDiscuss, detailItems, openDiscuss, pollDiscussions, taskItems, visibleSessions }} from "./discuss.js";

const root = {json.dumps(str(self.root))};
const helperBin = {json.dumps(str(helper_bin))};
const projA = {json.dumps(proj_a)};
const taskA = {json.dumps(task_a)};

const pending = [];
const cx = {{
  focus_handle: () => ({{ focus() {{}} }}),
  notify: () => {{}},
  spawn: (fn) => {{ const p = Promise.resolve().then(() => fn(cx)); pending.push(p); return p; }},
  timer: {{ every: () => {{}} }},
}};
const drain = async () => {{ while (pending.length) await pending.shift(); }};

const nx = new MavenNexus();
nx.init({{}}, cx);
nx.client.runtimeRoot = root;
nx.client.helperBin = helperBin;
await nx.client.connect(["projects", "tasks", "health"]);

nx.selectedProjectId = projA;
nx.loadMachinesAndTransport(cx);
await drain();
assert.equal(nx.machineList.length, 1);
assert.equal(nx.machineHealth.local, true);
nx.diagnoseMachine(nx.machineList[0].device_id, cx);
await drain();
assert.ok(Array.isArray(nx.machineDiagnose.checks));

const projB = {json.dumps(proj_b)};
await nx._loadActivityData("inventory");
assert.equal(nx.projectView.global.unique_asset_count, 1);
assert.equal(nx.projectView.inventory.assets.length, 1);
const asset = nx.projectView.inventory.assets[0];
nx.openDetail("asset", asset, cx);
await drain();
assert.deepEqual(detailItems(nx.detail), [{{ project_id:asset.project_id, kind:"inventory.asset", id:asset.asset_id, revision:asset.revision }}]);

// One popover: this machine first, then each connected one. Only a session that can take the items starts anything.
const live = nx.client.request, sent = [];
const offered = (device_id, address, extra) => ({{ device_id, address, harness:"omp", session_id:"s-"+address, project_id:projA, project:"Atlas",
  activity:"idle", name:"", group:"project", disabled:null, ...extra }});
let started = 0;
nx.client.request = async (op, args) => {{
  sent.push([op, args]);
  if (op === "discussion.sessions") return args.device_id
    ? {{ sessions:[offered("far", "box/t4", {{ name:"Remote review" }})] }}
    : {{ sessions:[offered("here", "t2", {{ name:"Audit" }}), offered("here", "t3", {{ name:"Beta work", group:"other", disabled:"Works in Beta, not Atlas." }})],
        machines:[{{ device_id:"far", name:"box", state:"connected" }}, {{ device_id:null, name:"spare", state:"not_linked" }}],
        start:{{ title:"Atlas", folders:[{{ id:"w1", path:"/alpha" }}], harnesses:["omp","agy"], reason:null }} }};
  if (op === "discussion.start") {{
    if (!started++) throw new Error("Lost reply");
    return {{ id:args.id, state:"waiting", active:true, address:args.session?.address ?? null, count:1 }};
  }}
  if (op === "discussion.status") return {{ items:[{{ id:nx.discussions[0].id, state:"waiting", active:true, address:"t8", count:1 }}] }};
  return live.call(nx.client, op, args);
}};
globalThis.testCommands = [];
globalThis.testAgents = [{{ address:"t2" }}];
openDiscuss(nx, "asset", {{ items:detailItems(nx.detail) }}, cx);
await drain();
assert.deepEqual(sent.map(([op, a]) => [op, a.device_id]), [["discussion.sessions", undefined], ["discussion.sessions", "far"]]);
const names = () => visibleSessions(nx.discuss).map(s => s.title);
assert.deepEqual(names(), ["Audit", "Beta work", "Remote review"]);
nx.discuss.input._v = "box remote";
assert.deepEqual(names(), ["Remote review"]);
// A lost reply keeps the popover open and retries the same request, not a second one.
const choice = {{ session:{{ device_id:"here", harness:"omp", session_id:"s-t2", address:"t2", name:"Audit" }} }};
beginDiscuss(nx, choice, cx);
await drain();
assert.match(nx.discuss.error, /^Lost reply[.] The request may have arrived/);
assert.deepEqual(globalThis.testCommands, []);
beginDiscuss(nx, choice, cx);
await drain();
const [first, second] = sent.filter(([op]) => op === "discussion.start").map(([, a]) => a);
assert.equal(first.id, second.id);
assert.deepEqual(second.items, detailItems(nx.detail));
assert.equal(nx.discuss, null);
assert.deepEqual(globalThis.testCommands, [["agent.focus", {{ terminal:"t2" }}]]);
// A new session has no terminal yet. It is focused once, when the service reports one.
openDiscuss(nx, "asset", {{ items:detailItems(nx.detail) }}, cx);
await drain();
beginDiscuss(nx, {{ new:{{ folder:"w1", harness:"agy" }} }}, cx);
await drain();
globalThis.testCommands.length = 0;
pollDiscussions(nx, cx);
await drain();
pollDiscussions(nx, cx);
await drain();
// Its pane reaches this window a moment later. Without one, it still opens, just once.
arrive(nx);
assert.deepEqual(globalThis.testCommands, []);
nx.goingTo.by = 0;
arrive(nx);
arrive(nx);
assert.deepEqual(globalThis.testCommands, [["terminal.keep", {{ terminal:"t8", place:"tab" }}]]);
// Changing what is open closes the choice, so items and session can never be mixed.
openDiscuss(nx, "asset", {{ items:detailItems(nx.detail) }}, cx);
nx.closeDetail(cx);
assert.equal(nx.discuss, null);
await drain();
nx.client.request = live;
globalThis.testAgents = [];
await nx._loadActivityData("knowledge");
assert.equal(nx.projectView.items.length, 1);
nx.setActivity("knowledge", cx);
nx.selectProject(projB, cx);
await drain();
assert.equal(nx.projectView.items.length, 37);
assert.ok(nx.projectView.items.every(k => k.project_id === projB));
nx.knowledgeQuery = "Runbook";
nx.runKnowledgeSearch(cx);
await drain();
assert.equal(nx.projectView.items.length, 37);
nx.toggleNewKnowledge(cx);
nx.knowledgeDraft.title = "Only for Beta";
nx.knowledgeDraft.body = "Keep in Beta";
nx.selectProject(projA, cx);
nx.saveKnowledgeProposal(cx);
await drain();
assert.equal(nx.projectView.items.length, 1);
assert.equal(nx.notes.get(projB).title, "Only for Beta");
assert.equal(nx.creatingKnowledge, false);
const realRequest = nx.client.request.bind(nx.client);
let finishOld;
nx.client.request = () => new Promise(resolve => {{ finishOld = resolve; }});
const delayed = nx._fetchProjectView("knowledge");
nx.client.request = realRequest;
nx.selectProject(projB, cx);
await drain();
finishOld({{ items: [{{ project_id: projA }}] }});
await delayed;
assert.equal(nx.projectView.items.length, 37);
nx.client.request = async () => {{ throw new Error("unavailable"); }};
await nx._fetchProjectView("knowledge");
assert.ok(nx.projectView.error);
assert.equal(nx.projectView.items, undefined);
nx.client.request = realRequest;
nx.selectProject(projA, cx);
await drain();

nx.loadActivityView(cx);
await drain();
assert.ok(nx.recentChanges.length >= 3);
nx.openDetail("change", {{project_id:projA, kind:"task", id:taskA}}, cx);
await drain();
assert.equal(nx.detail.current.id, taskA);
nx.openDetail("change", {{project_id:projA, kind:"task", id:"missing"}}, cx);
await drain();
assert.match(nx.detail.error, /unavailable/);
nx.closeDetail(cx);
nx.inspectRecordHistory(projA, "task", taskA, cx);
await drain();
assert.equal(nx.recordHistory.length, 2);
nx.previewUndo({{ project_id: projA, kind: "task", id: taskA }}, nx.recordHistory[0], nx.recordHistory[1], cx);
await drain();
assert.ok(nx.undoPreview.restore.includes("state"));

nx.loadSettingsView(cx);
await drain();
assert.equal(nx.settingsData.templatesInfo.exists.layout, true);
const service = {{ mode: "service", vault_id: "a".repeat(26) }};
const disabled = {{ ...service, mode: "disabled" }};
assert.deepEqual(nx.access.policy, service);
const request = nx.client.request.bind(nx.client);
const writes = [];
let finishGet;
const getStarted = new Promise(start => {{
  nx.client.request = (op, args) => {{
    if (op === "secret.access.get") return new Promise(resolve => {{ finishGet = resolve; start(); }});
    if (op === "secret.access.set") writes.push(args);
    return request(op, args);
  }};
}});
const beforeDisable = nx.access;
const lateRefresh = nx._fetchSettingsData();
await getStarted;
nx.toggleAccess(beforeDisable, cx);
nx.toggleAccess(beforeDisable, cx);
await drain();
finishGet(service);
await lateRefresh;
assert.deepEqual(nx.access.policy, disabled);
nx.toggleAccess(beforeDisable, cx); // A delayed Disable click must never resume access.
await drain();
assert.equal(writes.length, 1);
nx.toggleAccess(nx.access, cx);
await drain();
assert.deepEqual(nx.access.policy, service);
assert.deepEqual(writes.map(w => w.expected), [service, disabled]);
assert.equal(new Set(writes.map(w => w.request_id)).size, 2);
nx.client.request = request;

// A newer CLI choice wins; stale Settings cannot overwrite it or imply success.
await request("secret.access.set", {{ mode:"disabled", expected:service, request_id:"external-disabled" }});
nx.toggleAccess(nx.access, cx);
await drain();
assert.match(nx.access.notice, /changed elsewhere.*Refresh/);
assert.deepEqual(await request("secret.access.get", {{}}), disabled);
await nx._loadActivityData("settings");
assert.deepEqual(nx.access.policy, disabled);
nx.client.request = async () => {{ throw new Error("untrusted detail"); }};
nx.toggleAccess(nx.access, cx);
await drain();
assert.match(nx.access.notice, /Refresh/);
assert.ok(!nx.access.notice.includes("untrusted detail"));
nx.client.request = request;
nx.updateUiPreference("inboxPageSize", 25, cx);
await drain();
assert.equal(nx.inboxPageSize, 25);

nx.pingRuntime(cx);
await drain();
assert.match(String(nx.statusNotice), /ping OK/i);

// A late result from an old session cannot become a policy for the new one.
await nx._fetchSettingsData();
const prevSess = nx.client.sessionId;
const staleAccess = nx.access;
let finishSave;
nx.client.request = () => new Promise(resolve => {{ finishSave = resolve; }});
nx.toggleAccess(staleAccess, cx);
const oldSave = pending.shift();
await Promise.resolve();
nx.client.request = request;
nx.reconnectNow(cx);
await drain();
assert.equal(nx.client.isConnected(), true);
assert.notEqual(nx.client.sessionId, prevSess);
const afterReconnect = nx.access;
finishSave(service);
await oldSave;
assert.equal(nx.access, afterReconnect);
nx.toggleAccess(staleAccess, cx);
await drain();
assert.deepEqual(await request("secret.access.get", {{}}), disabled);
await nx._fetchSettingsData();
assert.equal(nx.access.session, nx.client.sessionId);
assert.deepEqual(nx.access.policy, disabled);

// Same space, misleading folder and title: the focused terminal decides.
globalThis.testSpaces = [{{id:"s", folder:"/wrong", machine:null}}];
const focus = (terminal, cwd) => {{
  globalThis.testFocused = {{terminal, cwd, space:"s", tab:"one", pane:terminal}};
  nx._follow(cx);
}};
const sessionRequest = nx.client.request.bind(nx.client);
nx.client.request = (op,args) => op === "ui.workspace.resolve"
  ? Promise.resolve(args.cwd === "/unknown" ? {{status:"ambiguous"}} :
    {{status:"matched", project_id:args.cwd === "/alpha" ? projA : projB}})
  : sessionRequest(op,args);
nx.setActivity("projects", cx);
focus("t7","/alpha");
await drain();
assert.equal(nx.selectedProjectId, projA);
const picked = nx.snapshot.tasks.find(t => t.project_id === projA);
nx.toggleSelect(picked, 1, cx);
assert.deepEqual(taskItems(nx.selectedTasks), [{{ project_id:projA, kind:"task", id:picked.id, revision:picked.revision }}]);
nx.taskDraft.title = "Remember Alpha";
nx._persistLocalDraft();
nx.openDetail("task", picked, cx);
await drain();
nx.toggleEditTask(picked, cx);
assert.equal(nx.taskDraft.title, "Remember Alpha");
assert.equal(nx.selectedTasks.size, 1);
nx.closeDetail(cx);
nx.toggleScopePin(cx);
focus("t12","/beta");
await drain();
assert.equal(nx.selectedProjectId, projA);
globalThis.testFocused = null;
nx.toggleScopePin(cx);
await drain();
assert.equal(nx.selectedProjectId, projB);
assert.equal(nx.selectedTasks.size, 0);
assert.equal(nx.knowledgeDraft.title, "Only for Beta");
assert.equal(nx.taskDraft.title, "");
nx.taskDraft.title = "Quick task";
nx.quickAddTask(cx);
await drain();
assert.ok(nx.snapshot.tasks.some(t => t.project_id === projB && t.data.title === "Quick task"));
focus("t7","/alpha");
await drain();
assert.equal(nx.taskDraft.title, "Remember Alpha");
const {{ routeIssue, taskDates, textSize, formatTimestamp, summarizeTransportProgress }} = await import("./views.mjs");
const herdr = await import("./shim_herdr.mjs");
const peer = {{device_id:"device",route:{{transport:"herdr", route:"studio", enabled:true, failures:2}}}};
nx.routeMachines = [{{name:"other",layout:"unavailable"}}];
assert.equal(routeIssue(nx, peer).label, "studio · Sync failed");
nx.routeMachines = [{{name:"studio",layout:"unavailable"}}];
assert.equal(routeIssue(nx, peer).label, "studio offline");
assert.match(routeIssue(nx, peer).remedy, /Reconnect/);
const disabledPeer = {{...peer,route:{{...peer.route,enabled:false}}}};
assert.equal(summarizeTransportProgress({{peers:[disabledPeer]}}).failedRoutes, 0);
disabledPeer.route.error = "Review trust";
const summary = summarizeTransportProgress({{peers:[disabledPeer]}});
assert.equal(summary.failedRoutes, 1);
assert.deepEqual(routeIssue(nx,summary.firstIssue),{{label:"studio · Route unavailable",remedy:"Review trust"}});
assert.equal(formatTimestamp("no timestamp"), "Unknown");
assert.match(formatTimestamp("2026-01-01T12:00:00Z"), /UTC[+-]\\d\\d:\\d\\d$/);
assert.match(taskDates({{recorded_at:"2026-01-01T12:00:00Z"}}), /Created Unknown · Updated Unknown · Recorded here/);
assert.match(taskDates({{added_on:"2020-03-01",legacy_written_at:"2020-03-03T09:01:02.123456Z"}}),
  /Added 2020-03-01 \\(date only\\) · Updated Unknown · Legacy write .*\\.123456 UTC/);
assert.match(taskDates({{imported_on:"2020-03-01",saved_by:"2020-03-03T12:00:00Z"}}),
  /Created Unknown · Saved by .*\\(receipt\\) · Imported 2020-03-01/);
nx.changeTextScale(140, cx);
assert.equal(textSize(10), 14);
assert.equal(herdr.shared("maven.nexus.textScale"), 140);
nx.changeTextScale(100, cx);
assert.equal(textSize(10), 10);

// Matching titles and mod panes in other spaces are not the destination.
globalThis.testSpaces = [{{id:"s",active:true,tabs:[{{id:"one",active:true}},{{id:"named",name:"Nexus"}}]}}];
globalThis.testPanes = [{{tab:"one",pane:"t7",terminal:"t7"}},{{tab:"other",pane:"p2",mod:"maven-nexus"}}];
globalThis.testCommands = [];
nx.toggleScopePin(cx);
nx.openTab(cx);
assert.deepEqual(testCommands.pop(), ["tab.new",{{space:"s",name:"Nexus",mod:"maven-nexus",props:{{part:"tab"}}}}]);
testSpaces[0].tabs.push({{id:"actual",name:"Renamed"}});
testPanes.push({{tab:"actual",pane:"pn",mod:"maven-nexus"}},{{tab:"actual",pane:"pt",terminal:"t14"}});
nx.openTab(cx);
assert.deepEqual(testCommands.splice(0), [["tab.select",{{id:"actual"}}],["pane.focus",{{pane:"pn"}}]]);
globalThis.testProps = {{part:"tab",projectId:projB,helperBin:"not-a-launcher"}};
globalThis.testLayout = {{id:"nexus-workspace",hidden:true}};
const tab = new MavenNexus();
tab.init({{}}, cx);
const render = nx.renderWorkspace;
nx.renderWorkspace = function(t, handle, inTab) {{ return [this.client, this.taskDraft, this.scopePinned, inTab]; }};
assert.deepEqual(tab.render(), [nx.client, nx.taskDraft, true, true]);
nx.renderWorkspace = render;
testSpaces[0].tabs[0].active = false;
testSpaces[0].tabs.at(-1).active = true;
globalThis.testProps = {{part:"workspace"}};
nx._dirty = false;
await nx._loadInitial(cx, {{mode:"activity"}});
assert.ok(testCommands.some(([cmd]) => cmd === "maven-nexus.repaint"));
testCommands.length = 0;
await tab.close();
assert.equal(nx.client.isConnected(), true);
nx.dock(cx);
const expectedReturn = [["tab.select",{{id:"one"}}],["pane.focus",{{pane:"t7"}}],["layout.show",{{id:"nexus-workspace"}}]];
assert.deepEqual(testCommands.splice(0), expectedReturn);
nx.dock(cx); // selecting the existing mod tab directly did not run openTab again
assert.deepEqual(testCommands.splice(0), expectedReturn);
nx.openTab(cx);
testSpaces[0].tabs.shift();
nx.dock(cx);
assert.equal(testCommands.length, 2);
assert.match(nx.statusNotice, /Original tab unavailable/);
globalThis.testLayout = globalThis.testProps = undefined;
nx.toggleScopePin(cx);
await drain();

const row = nx.snapshot.tasks.find(r => r.id === picked.id && r.project_id === projA);
nx.setActivity("projects", cx);
nx.tasksPage = 3;
nx.projectTaskFilter = "active";
nx.projectTaskQuery = "keep this";
const originalScroll = nx.wsScrolls.projects;
nx.openDetail("task", row, cx);
const itemScroll = nx.detailScroll;
nx.inspectRecordHistory(projA, "task", row.id, cx);
await drain();
nx.openDetail("revision", nx.recordHistory[0], cx, {{target:nx.historyTarget}});
nx.back(cx);
assert.equal(nx.historyTarget.id, row.id);
nx.back(cx);
await drain();
assert.equal(nx.detail.record.id, row.id);
assert.equal(nx.detail.error, undefined);
assert.equal(nx.detailScroll, itemScroll);
nx.back(cx);
assert.equal(nx.detail, null);
assert.equal(nx.currentActivity(), "projects");
assert.deepEqual([nx.tasksPage,nx.projectTaskFilter,nx.projectTaskQuery,nx.wsScrolls.projects], [3,"active","keep this",originalScroll]);
nx.openDetail("task", row, cx);
nx.inspectRecordHistory(projA, "task", row.id, cx);
await drain();
nx.snapshot.tasks = nx.snapshot.tasks.map(t => t === row ? {{...t,revision:"different"}} : t);
nx.back(cx);
assert.equal(nx.detail, null);
assert.match(nx.statusNotice, /changed/);
focus("t7","/unknown");
await drain();
assert.equal(nx.selectedProjectId, null);
assert.match(nx.scopeNote, /Ambiguous/);
await nx.close();
console.log("JS_OPS_METHODS_OK");
""",
                    encoding="utf-8",
                )
                js_res = subprocess.run([node_bin, str(runner)], env=os.environ.copy(), capture_output=True, text=True, timeout=25)
                self.assertEqual(js_res.returncode, 0, f"JS ops test failed:\nstdout={js_res.stdout}\nstderr={js_res.stderr}")
                self.assertIn("JS_OPS_METHODS_OK", js_res.stdout)

    # ------------------------------------------------------------------
    # 7. Second Pass: Realistic Scale (3014 tasks, 2564 plan, 50 inbox, 22 cal),
    #    10-view navigation/scroll/filter/pagination, coalesced cadence,
    #    zero extra helper per refresh, and peer.status integrity + route progress
    # ------------------------------------------------------------------

    def test_realistic_scale_cadence_all_views_and_peer_transport_progress(self) -> None:
        proj_a = str(uuid4())
        task_a = str(uuid4())

        # Seed store BEFORE starting service so _UIHub starts at non-zero sequence (no spurious reset gap!)
        s_pre = Store(self.root)
        try:
            s_pre.put(proj_a, "project", proj_a, {"title": "Scale Ops", "state": "active"}, expected=None, request_id=f"sp-{uuid4()}")
            r1 = s_pre.put(proj_a, "task", task_a, {"title": "Scale Target", "state": "open", "priority": 1}, expected=None, request_id=f"st1-{uuid4()}")
            s_pre.put(proj_a, "task", task_a, {"title": "Scale Target v2", "state": "in_progress", "priority": 1}, expected=r1["revision"], request_id=f"st2-{uuid4()}")
            pre_seq = s_pre.sequence()
            self.assertGreaterEqual(pre_seq, 3)
        finally:
            s_pre.close()

        # 1. Live service check: _UIHub starts at live sequence, peer.status includes integrity,
        #    and live activity.undo preview returns server preview digest while apply stays rejected!
        with _LiveServiceHarness(self.root):
            async def _live_checks() -> None:
                tkt = service.request(self.root, "ui.ticket", {})
                async with ws_connect(tkt["url"]) as ws:
                    ok = await _auth_client(ws, tkt)
                    self.assertGreaterEqual(ok["sequence"], pre_seq)

                    # Subscribe at live sequence -> MUST NOT trigger spurious sequence_gap/store_reset!
                    sub = await _rpc(ws, {"type": "subscribe", "id": "sub1", "projections": ["tasks", "projects", "health"], "sequence": ok["sequence"]})
                    self.assertTrue(sub["ok"])
                    self.assertFalse(sub["result"]["snapshot_required"])

                    ps = await _rpc(ws, {"type": "req", "id": "ps1", "op": "peer.status", "args": {}})
                    self.assertTrue(ps["ok"])
                    self.assertIn("integrity", ps["result"])
                    self.assertEqual(ps["result"]["integrity"]["state"], "pending")

                    th = await _rpc(ws, {"type": "req", "id": "th1", "op": "task.history", "args": {"project_id": proj_a, "id": task_a}})
                    self.assertTrue(th["ok"])
                    revs = th["result"]["items"]
                    self.assertEqual(len(revs), 2)

                    # Server-side activity.undo preview (no 'preview' token) now succeeds on UI wire!
                    uprev = await _rpc(ws, {
                        "type": "req", "id": "up1", "op": "activity.undo",
                        "args": {
                            "project_id": proj_a, "kind": "task", "id": task_a,
                            "before": revs[0]["revision"], "after": revs[1]["revision"],
                        },
                    })
                    self.assertTrue(uprev["ok"], f"activity.undo preview failed: {uprev}")
                    self.assertEqual(len(uprev["result"]["preview"]), 64)
                    self.assertIn("state", uprev["result"]["restore"])

                    # Submitting with 'preview' token MUST STILL BE REJECTED on UI wire!
                    uapply = await _rpc(ws, {
                        "type": "req", "id": "up2", "op": "activity.undo",
                        "args": {
                            "project_id": proj_a, "kind": "task", "id": task_a,
                            "before": revs[0]["revision"], "after": revs[1]["revision"],
                            "preview": uprev["result"]["preview"],
                            "request_id": f"ua-{uuid4()}",
                        },
                    })
                    self.assertFalse(uapply["ok"])
                    self.assertEqual(uapply["error"]["code"], "owner_review_required")

            asyncio.run(_live_checks())

            # 2. Node ESM live cadence, 10-view navigation, persistent scroll handles, & zero extra helper test
            node_bin = shutil.which("node")
            if node_bin is not None:
                js_dir = self.root / "js-cadence"
                js_dir.mkdir(mode=0o700)
                helper_bin = js_dir / "maven"
                helper_bin.write_text(
                    f"#!/bin/sh\nexec {sys.executable!r} -B -m tools.maven.cli \"$@\"\n",
                    encoding="utf-8",
                )
                os.chmod(helper_bin, 0o700)
                base_mods = ui._templates_dir() / "mods"
                (js_dir / "shim_herdr.mjs").write_text(
                    """
import { execFile } from "node:child_process";
import os from "node:os";
export function home() { return os.homedir(); }
export function exec(cmd, args = [], opts = {}) {
  return new Promise((resolve, reject) => {
    execFile(cmd, args, { timeout: opts.timeout || 10000 }, (err, stdout, stderr) => {
      if (err && typeof err.code !== "number") { reject(err); return; }
      resolve({ code: err ? err.code : 0, stdout: String(stdout), stderr: String(stderr) });
    });
  });
}
export function checking() { return true; }
export function agents() { return globalThis.testAgents || []; }
export function spaces() { return globalThis.testSpaces || []; }
export function focused() { return globalThis.testFocused || null; }
export function machines() { return globalThis.testMachines || []; }
export function panes() { return globalThis.testPanes || []; }
export function layout() { return globalThis.testLayout || {}; }
export function layoutOptions() { return {}; }
export function props() { return globalThis.testProps || {}; }
export function run(op,args) { globalThis.testCommands?.push([op,args]); }
export function theme() { return {}; }
export function window() { return { visible: true }; }
const _shared = new Map();
export function shared(k) { return _shared.get(k); }
export function setShared(k, v) { _shared.set(k, v); }
export function nextCommand() { return new Promise(() => {}); }
""",
                    encoding="utf-8",
                )
                (js_dir / "shim_ws.mjs").write_text(
                    """
export const WebSocket = {
  connect(url) {
    return new Promise((resolve, reject) => {
      const ws = new globalThis.WebSocket(url);
      const queue = [];
      const waiters = [];
      let closed = false;
      ws.addEventListener("open", () => {
        resolve({
          read() {
            if (queue.length) return Promise.resolve(queue.shift());
            if (closed) return Promise.reject(new Error("WebSocket closed"));
            return new Promise((res, rej) => waiters.push({ res, rej }));
          },
          write(data) { ws.send(data); return Promise.resolve(); },
          close() { ws.close(); return Promise.resolve(); },
        });
      });
      ws.addEventListener("message", (ev) => {
        const data = typeof ev.data === "string" ? ev.data : String(ev.data);
        if (waiters.length) waiters.shift().res(data);
        else queue.push(data);
      });
      ws.addEventListener("close", () => {
        closed = true;
        while (waiters.length) waiters.shift().rej(new Error("WebSocket closed"));
      });
      ws.addEventListener("error", () => {
        if (ws.readyState === globalThis.WebSocket.CONNECTING) reject(new Error("WebSocket connect failed"));
      });
    });
  },
};
""",
                    encoding="utf-8",
                )
                (js_dir / "shim_kit.mjs").write_text("export class View {}\nexport function div() { return {}; }\nexport { div as image };\n", encoding="utf-8")
                (js_dir / "shim_base.mjs").write_text(
                    "export function h_flex() { return {}; }\nexport function v_flex() { return {}; }\n"
                    "let _shId = 0;\n"
                    "export const ScrollHandle = { new: () => ({ _id: ++_shId, scroll_to_item(){} }) }, Scrollbar = {};\n"
                    "export const Input = { new: () => ({}) };\n"
                    "export const InputState = { new: (o = {}) => ({ _v: o.value || '', value() { return this._v; }, on() {}, release() {} }) };\n",
                    encoding="utf-8",
                )
                def _patch(src: str) -> str:
                    return (
                        src.replace('from "herdr"', 'from "./shim_herdr.mjs"')
                        .replace('from "websocket"', 'from "./shim_ws.mjs"')
                        .replace('from "crypto"', 'from "node:crypto"')
                        .replace('from "gpui-kit"', 'from "./shim_kit.mjs"')
                        .replace('from "gpui-base"', 'from "./shim_base.mjs"')
                        .replace('from "./views.js"', 'from "./views.mjs"')
                    )
                (js_dir / "nx_protocol.mjs").write_text(_patch((base_mods / "maven-nexus" / "protocol.js").read_text(encoding="utf-8")), encoding="utf-8")
                (js_dir / "views.mjs").write_text(_patch((base_mods / "maven-nexus" / "views.js").read_text(encoding="utf-8")), encoding="utf-8")
                _detail_modules(js_dir)
                (js_dir / "main.mjs").write_text(
                    _patch((base_mods / "maven-nexus" / "main.js").read_text(encoding="utf-8")).replace('from "./protocol.js"', 'from "./nx_protocol.mjs"'),
                    encoding="utf-8",
                )
                runner = js_dir / "run_cadence.mjs"
                runner.write_text(
                    f"""
import assert from "node:assert/strict";
import MavenNexus from "./main.mjs";
import {{ ACTIVITIES }} from "./views.mjs";

const root = {json.dumps(str(self.root))};
const helperBin = {json.dumps(str(helper_bin))};
const projA = {json.dumps(proj_a)};
const taskA = {json.dumps(task_a)};

const pending = [];
const cx = {{
  focus_handle: () => ({{ focus() {{}} }}),
  notify: () => {{}},
  spawn: (fn) => {{ const p = Promise.resolve().then(() => fn(cx)); pending.push(p); return p; }},
  timer: {{ every: () => {{}} }},
}};
const drain = async () => {{ while (pending.length) await pending.shift(); }};

const nx = new MavenNexus();
nx.init({{}}, cx);
nx.client.runtimeRoot = root;
nx.client.helperBin = helperBin;

assert.ok(ACTIVITIES.some(a => a.id === "inventory"));
const initialScrollIds = Object.fromEntries(ACTIVITIES.map(a => [a.id, nx.wsScrolls[a.id]._id]));
assert.equal(new Set(Object.values(initialScrollIds)).size, ACTIVITIES.length);

// Connect ONCE (ticketFetchCount === 1)
await nx.client.connect(["projects", "tasks", "plan", "calendar", "health"]);
nx._subscribed = "today";
await nx._loadInitial(cx, {{ mode: "snapshot" }});
await drain();
assert.equal(nx.client.ticketFetchCount, 1);
assert.equal(nx.snapshotCount, 1);

// Navigate across all views via setActivity + _tick
for (const act of ACTIVITIES) {{
  // Do not discover installed harnesses or touch live sessions in this disposable test.
  const call = nx.client.request.bind(nx.client);
  if (act.id === "versions") nx.client.request = (op, args) => op === "ui.versions"
    ? Promise.resolve({{machines:[{{ machine_name: "Test host" }}]}}) : call(op, args);
  nx.setActivity(act.id, cx);
  nx._tick(cx);
  await drain();
  if (act.id === "versions") {{
    assert.equal(nx.versions.report.machines[0].machine_name, "Test host");
    nx.client.request = (op, args) => op === "ui.versions"
      ? Promise.resolve({{machines:[{{machine_name:"Changed host"}}]}}) : call(op,args);
    nx.openDetail("version", nx.versions.report.machines[0], cx);
    nx.refreshSnapshot(cx);
    await drain();
    assert.equal(nx.detail, null);
    assert.equal(nx.versions.report.machines[0].machine_name, "Changed host");
    nx.client.request = call;
  }}
}}
assert.equal(nx.client.ticketFetchCount, 1);
assert.ok(nx.snapshotCount <= 3, `Expected <=3 snapshots across activities, got ${{nx.snapshotCount}}`);

// ScrollHandle identities unchanged across all switches & refreshes (no synthetic scroll jump)
for (const act of ACTIVITIES) {{
  assert.equal(nx.wsScrolls[act.id]._id, initialScrollIds[act.id]);
}}

// Rapid background 'changed' events on 'projects' MUST coalesce (no per-second snapshot serialization!)
nx.setActivity("projects", cx);
nx._tick(cx);
await drain();
const snapsBeforeBurst = nx.snapshotCount;
nx.client.onEvent({{type:"event", kind:"changed", projections:["projects"], items:[{{kind:"knowledge"}}]}});
assert.equal(nx._needsSnapshot, false);
assert.equal(nx._needsLightReload, true);
for (let i = 0; i < 6; i++) {{
  nx.client.onEvent({{ type: "event", kind: "changed", projections: ["tasks"], sequence: 100 + i }});
  nx._tick(cx);
  await drain();
}}
assert.equal(nx.snapshotCount, snapsBeforeBurst, "Rapid changed events must coalesce within minSnapshotIntervalMs");

// On 'machines', background 'changed' events do NOT serialize view.snapshot at all!
nx.setActivity("machines", cx);
nx._tick(cx);
await drain();
const snapsOnMachines = nx.snapshotCount;
nx._lastLightRefreshAt = 0;
nx.client.onEvent({{ type: "event", kind: "changed", projections: ["health"], sequence: 200 }});
nx._tick(cx);
await drain();
assert.equal(nx.snapshotCount, snapsOnMachines, "Machines view must use lightweight refresh, not view.snapshot");
assert.equal(nx.client.ticketFetchCount, 1, "Refresh must never spawn a new helper");

// Live activity.undo preview over WS returns real 64-char server preview digest!
nx.inspectRecordHistory(projA, "task", taskA, cx);
await drain();
nx.previewUndo({{ project_id: projA, kind: "task", id: taskA }}, nx.recordHistory[0], nx.recordHistory[1], cx);
await drain();
assert.equal(nx.undoPreview.preview.length, 64);

await nx.close();
console.log("CADENCE_AND_VIEWS_OK");
""",
                    encoding="utf-8",
                )
                c_res = subprocess.run([node_bin, str(runner)], env=os.environ.copy(), capture_output=True, text=True, timeout=25)
                self.assertEqual(c_res.returncode, 0, f"Cadence JS test failed:\nstdout={c_res.stdout}\nstderr={c_res.stderr}")
                self.assertIn("CADENCE_AND_VIEWS_OK", c_res.stdout)

        # 3. Realistic-scale GPUI render test (3014 tasks, 2564 plan, 50 inbox, 22 calendar + peer.status integrity/route progress)
        herdr_bin = shutil.which("herdr-app")
        if herdr_bin is None:
            self.skipTest("herdr-app binary not installed")

        info = ui._templates_info("all")
        iso_home = self.root / "herdr-scale"
        shutil.copytree(Path(info["base_dir"]) / "mods", iso_home / "mods")
        shutil.copytree(Path(info["base_dir"]) / "layouts", iso_home / "layouts")
        shutil.copytree(Path(info["base_dir"]) / "themes", iso_home / "themes")
        env = {**os.environ, "HERDR_APP_HOME": str(iso_home)}

        nx_dir = iso_home / "mods" / "maven-nexus"
        (nx_dir / "main.js").rename(nx_dir / "orig_main.js")
        (nx_dir / "main.js").write_text(
            """
import { View } from "gpui-kit";
import { v_flex } from "gpui-base";
import { theme } from "herdr";
import MavenNexus from "./orig_main.js";
import {
  ACTIVITIES,
  densityMetrics,
  renderTodayView,
  renderInboxView,
  renderCalendarView,
  renderProjectsView,
  renderKnowledgeView,
  renderInventoryView,
  renderWorkforceView,
  renderDetail,
  renderMachinesView,
  renderActivityView,
  renderHealthView,
  renderSettingsView,
} from "./views.js";

export default class ScaleSpecCheck extends View {
  init(p, cx) {
    this.nx = new MavenNexus();
    this.nx.init(p, cx);
    const pid = "11111111-1111-4111-8111-111111111111";
    const tasks = Array.from({ length: 3014 }, (_, i) => ({
      project_id: pid,
      id: `task-${i + 1}`,
      revision: `rev-${i + 1}`,
      state: i % 5 === 0 ? "blocked" : i % 3 === 0 ? "in_progress" : "open",
      data: { title: `Realistic Task ${i + 1}`, priority: (i % 4) + 1, state: i % 5 === 0 ? "blocked" : "open" },
    }));
    const plan = Array.from({ length: 2564 }, (_, i) => ({
      row_type: i % 2 === 0 ? "focus_block" : "plan",
      title: `Plan Block ${i + 1}`,
      window: `09:00-10:00`,
    }));
    const inbox = Array.from({ length: 50 }, (_, i) => ({
      key: `msg-${i + 1}`,
      source: "slack:fixture",
      row_revision: `rev-${i + 1}`,
      title: `Inbox Subject ${i + 1}`,
      sender: `sender${i + 1}@example.org`,
    }));
    const calendar = Array.from({ length: 22 }, (_, i) => ({
      row_id: `ev-${i + 1}`,
      title: `Calendar Meeting ${i + 1}`,
      start: "2026-12-23T10:00:00Z",
      end: "2026-12-23T10:30:00Z",
      availability: "busy",
    }));
    this.nx.snapshot = {
      projects: [{ id: pid, project_id: pid, data: { title: "Production Core", state: "active" } }],
      tasks,
      plan,
      calendar,
      workers: [],
      health: { extensions: ["inbox", "collect", "calendar", "planning"], version: "0.2.0", services: { ui: "started", exchange: "started" }, conflicts: 0, coverage: "local_only_until_peer_receipt" },
    };
    Object.assign(this.nx.inbox, {source:"slack:fixture", rows:inbox,
      meta:{source:"slack:fixture", provider:"slack", account:"fixture", collector:"Example host", enabled:false,
        local:false, health:"disabled", hold:"Assigned elsewhere", next_action:"Restore the collector", open_gaps:1,
        coverage:{unavailable:1, indexing:0, other:0}},
      error:"Unable to refresh this source.",
      checked:new Map([[inbox[0].key, inbox[0].row_revision]])});
    this.nx.client.status = "connected";
    this.nx.client.ticketFetchCount = 1;
    this.nx.snapshotCount = 1;
    this.nx.lastSnapshotBytes = 2450000;
    this.nx._fresh = true;
    this.nx.peerStatus = {
      device_id: "dev-local-01",
      sequence: 5000,
      projection_epoch: 0,
      cleanup_pending: false,
      conflicts: 0,
      integrity: {
        state: "checking",
        last_verified: 1766490000,
        checked: 2048,
        through_sequence: 5000,
        next_check: 1766576400,
        error: null,
      },
      peers: [
        {
          device_id: "dev-peer-02",
          revoked: false,
          matched_at: null,
          route: {
            enabled: true,
            transport: "herdr",
            route: "workstation-b",
            receiver: false,
            wake: "herdr-signed-opaque-v1",
            sent: 80,
            remaining: 20,
            complete: false,
            last_verified: 1766490100,
            failures: 0,
            error: null,
            verified: true,
          },
        },
        {
          device_id: "dev-peer-03",
          revoked: false,
          matched_at: null,
          route: {
            enabled: true,
            transport: "herdr",
            route: "laptop-c",
            receiver: true,
            wake: "herdr-signed-opaque-v1",
            sent: 40,
            remaining: 0,
            complete: false,
            last_verified: 1766480000,
            failures: 2,
            error: "Check Herdr connection, reviewed pair and network authority",
            verified: false,
          },
        },
      ],
    };
    this.nx.peerConflicts = [{project_id:pid, kind:"collector_route", id:"private-route-id",
      heads:[{data:{body:"private-conflict-body"}}, {data:{body:"other"}}]}];
    this.nx.machineList = [
      { device_id: "dev-local-01", local: true, revoked: false, alias: "primary" },
      { device_id: "dev-peer-02", local: false, revoked: false, alias: "workstation-b" },
    ];
  }
  render() {
    const t = theme();
    const m = densityMetrics("comfortable");
    if (PASS === 0) return v_flex().size_full()
      .child(renderTodayView(this.nx, t, m))
      .child(renderInboxView(this.nx, t, m))
      .child(renderCalendarView(this.nx, t, m))
      .child(renderProjectsView(this.nx, t, m))
      .child(renderKnowledgeView(this.nx, t, m))
      .child(renderInventoryView(this.nx, t, m));
    return v_flex().size_full()
      .child(renderWorkforceView(this.nx, t, m, [
        {address:"fake-terminal", app:"omp", status:"blocked", space_name:"Test space", tab_name:"Test tab"},
      ]))
      .child(renderDetail(this.nx, t, m, {kind:"location", record:{location_type:"external",
        path_or_uri:"https://hidden-user@host.example.org/folder?private-query#fragment"}, extra:{}}))
      .child(renderDetail(this.nx, t, m, {kind:"knowledge", record:{project_id:this.nx.snapshot.projects[0].id,
        data:{title:"A knowledge record", body:"Untruncated_notes_and_source"}}, extra:{}}))
      .child(renderMachinesView(this.nx, t, m))
      .child(renderActivityView(this.nx, t, m))
      .child(renderHealthView(this.nx, t, m))
      .child(renderSettingsView(this.nx, t, m, { density: "comfortable", sidebar_button: "rail" }));
  }
}
""",
            encoding="utf-8",
        )
        # The app shows one view at a time and stops a render that runs too long, so do not draw them all in one.
        main, spec = (nx_dir / "main.js").read_text(encoding="utf-8"), ""
        for part in range(2):
            (nx_dir / "main.js").write_text(f"const PASS = {part};\n{main}", encoding="utf-8")
            spec_res = subprocess.run([herdr_bin, "check", str(nx_dir), "--print-spec"], env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(spec_res.returncode, 0, f"Scale GPUI spec check failed:\n{spec_res.stdout}\n{spec_res.stderr}")
            spec += spec_res.stdout
        # Bounded pagination: 3014 tasks & 2564 plan blocks render ONLY their current page (NOT row 3014 / block 2564!)
        self.assertIn("https://host.example.org/folder", spec)
        self.assertNotIn("hidden-user", spec)
        self.assertNotIn("private-query", spec)
        self.assertIn("Showing 1–50 of 3014 tasks (Page 1 of 61)", spec)
        self.assertIn("Showing 1–15 of 2564 plan blocks (Page 1 of 171)", spec)
        self.assertNotIn("Realistic Task 3014", spec)
        self.assertNotIn("Plan Block 2564", spec)
        self.assertIn("Inbox Subject 50", spec)
        self.assertIn("Restore the collector", spec)
        self.assertIn("2 enrolled · 2 peer(s) · 1 conflict(s)", spec)
        self.assertIn("Concurrent changes need review", spec)
        self.assertIn("Production Core · collector route · 2 versions", spec)
        self.assertNotIn("private-conflict-body", spec)
        self.assertNotIn("private-route-id", spec)
        self.assertIn("Try again", spec)
        self.assertNotIn("Move to…", spec)
        # Peer integrity & route progress fields wired cleanly
        for needle in (
            "Test space / Test tab",
            "Untruncated_notes_and_source",
            "LOCAL REVISION INTEGRITY",
            "INTEGRITY: CHECKING",
            "Checked: 2048 / seq 5000",
            "herdr · sender",
            "herdr · receiver",
            "wake: herdr-signed-opaque-v1",
            "Progress [████████░░] 80% · sent 80 · remaining 20 · complete: no",
            "laptop-c · Sync failed",
            "Check Herdr connection, reviewed pair and network authority",
            "Nexus text size",
            "Reset (100%)",
            "Created Unknown · Updated Unknown",
            "Integrity: checking (2048 checked)",
        ):
            self.assertIn(needle, spec)
        self.assertNotIn("[object Object]", spec)
        self.assertNotIn('{"', spec)
        self.assertNotIn('["', spec)

    # ------------------------------------------------------------------
    # 8. GPUI Substrate Simulation: throwing setTimeout/clearTimeout stub
    #    for mod code only, tick deadline sweep even when hidden, and
    #    direct Last error display in Settings
    # ------------------------------------------------------------------

    def test_gpui_no_settimeout_deadline_sweep_and_settings_error(self) -> None:
        base_mods = ui._templates_dir() / "mods"
        for js_file in base_mods.rglob("*.js"):
            src = js_file.read_text(encoding="utf-8")
            self.assertNotIn("setTimeout", src, f"{js_file} must not call setTimeout in GPUI")
            self.assertNotIn("clearTimeout", src, f"{js_file} must not call clearTimeout in GPUI")

        node_bin = shutil.which("node")
        if node_bin is not None:
            proj_a = str(uuid4())
            with _LiveServiceHarness(self.root):
                service.request(self.root, "project.save", {
                    "project_id": proj_a, "id": proj_a, "data": {"title": "Timer Guard", "state": "active"},
                    "expected": None, "request_id": f"tg-{uuid4()}",
                })
                js_dir = self.root / "js-gpui-timers"
                js_dir.mkdir(mode=0o700)
                helper_bin = js_dir / "maven"
                helper_bin.write_text(
                    f"#!/bin/sh\nexec {sys.executable!r} -B -m tools.maven.cli \"$@\"\n",
                    encoding="utf-8",
                )
                os.chmod(helper_bin, 0o700)

                (js_dir / "shim_herdr.mjs").write_text(
                    """
import { execFile } from "node:child_process";
import os from "node:os";
export function home() { return os.homedir(); }
export function exec(cmd, args = [], opts = {}) {
  return new Promise((resolve, reject) => {
    execFile(cmd, args, { timeout: opts.timeout || 10000 }, (err, stdout, stderr) => {
      if (err && typeof err.code !== "number") { reject(err); return; }
      resolve({ code: err ? err.code : 0, stdout: String(stdout), stderr: String(stderr) });
    });
  });
}
export function checking() { return true; }
export function agents() { return globalThis.testAgents || []; }
export function spaces() { return globalThis.testSpaces || []; }
export function focused() { return globalThis.testFocused || null; }
export function machines() { return globalThis.testMachines || []; }
export function panes() { return globalThis.testPanes || []; }
export function layout() { return globalThis.testLayout || {}; }
export function layoutOptions() { return {}; }
export function props() { return globalThis.testProps || {}; }
export function run(op,args) { globalThis.testCommands?.push([op,args]); }
export function theme() { return {}; }
export function window() { return { visible: globalThis.visible !== false }; }
const _shared = new Map();
export function shared(k) { return _shared.get(k); }
export function setShared(k, v) { _shared.set(k, v); }
export function nextCommand() { return new Promise(() => {}); }
""",
                    encoding="utf-8",
                )
                (js_dir / "shim_ws.mjs").write_text(
                    """
export const WebSocket = {
  connect(url) {
    return new Promise((resolve, reject) => {
      const ws = new globalThis.WebSocket(url);
      const queue = [];
      const waiters = [];
      let closed = false;
      ws.addEventListener("open", () => {
        resolve({
          read() {
            if (queue.length) return Promise.resolve(queue.shift());
            if (closed) return Promise.reject(new Error("WebSocket closed"));
            return new Promise((res, rej) => waiters.push({ res, rej }));
          },
          write(data) { ws.send(data); return Promise.resolve(); },
          close() { ws.close(); return Promise.resolve(); },
        });
      });
      ws.addEventListener("message", (ev) => {
        const data = typeof ev.data === "string" ? ev.data : String(ev.data);
        if (waiters.length) waiters.shift().res(data);
        else queue.push(data);
      });
      ws.addEventListener("close", () => {
        closed = true;
        while (waiters.length) waiters.shift().rej(new Error("WebSocket closed"));
      });
      ws.addEventListener("error", () => {
        if (ws.readyState === globalThis.WebSocket.CONNECTING) reject(new Error("WebSocket connect failed"));
      });
    });
  },
};
""",
                    encoding="utf-8",
                )
                (js_dir / "shim_kit.mjs").write_text("export class View {}\nexport function div() { return {}; }\nexport { div as image };\n", encoding="utf-8")
                (js_dir / "shim_base.mjs").write_text(
                    "export function h_flex() { return {}; }\nexport function v_flex() { return {}; }\n"
                    "export const ScrollHandle = { new: () => ({scroll_to_item(){}}) }, Scrollbar = {};\nexport const Input = { new: () => ({}) };\n"
                    "export const InputState = { new: (o = {}) => ({ _v: o.value || '', value() { return this._v; }, on() {}, release() {} }) };\n",
                    encoding="utf-8",
                )
                # Inject throwing setTimeout/clearTimeout stub into mod code ONLY (simulating GPUI shell).
                gpui_timer_guard = (
                    'const setTimeout = () => { throw new Error("setTimeout is not available in the shell: use cx.timer.after(ms, callback)"); };\n'
                    'const clearTimeout = () => { throw new Error("clearTimeout is not available in the shell"); };\n'
                )
                def _patch_mod(src: str) -> str:
                    patched = (
                        src.replace('from "herdr"', 'from "./shim_herdr.mjs"')
                        .replace('from "websocket"', 'from "./shim_ws.mjs"')
                        .replace('from "crypto"', 'from "node:crypto"')
                        .replace('from "gpui-kit"', 'from "./shim_kit.mjs"')
                        .replace('from "gpui-base"', 'from "./shim_base.mjs"')
                        .replace('from "./views.js"', 'from "./views.mjs"')
                    )
                    return gpui_timer_guard + patched

                (js_dir / "nx_protocol.mjs").write_text(_patch_mod((base_mods / "maven-nexus" / "protocol.js").read_text(encoding="utf-8")), encoding="utf-8")
                (js_dir / "views.mjs").write_text(_patch_mod((base_mods / "maven-nexus" / "views.js").read_text(encoding="utf-8")), encoding="utf-8")
                _detail_modules(js_dir)
                (js_dir / "main.mjs").write_text(
                    _patch_mod((base_mods / "maven-nexus" / "main.js").read_text(encoding="utf-8")).replace('from "./protocol.js"', 'from "./nx_protocol.mjs"'),
                    encoding="utf-8",
                )
                runner = js_dir / "run_gpui_timer_test.mjs"
                runner.write_text(
                    f"""
import assert from "node:assert/strict";
import MavenNexus from "./main.mjs";

const root = {json.dumps(str(self.root))};
const helperBin = {json.dumps(str(helper_bin))};
const projA = {json.dumps(proj_a)};

const pending = [];
const cx = {{
  focus_handle: () => ({{ focus() {{}} }}),
  notify: () => {{}},
  spawn: (fn) => {{ const p = Promise.resolve().then(() => fn(cx)); pending.push(p); return p; }},
  timer: {{ every: () => {{}} }},
}};
const drain = async () => {{ while (pending.length) await pending.shift(); }};

// 1. Both ticket scopes connect under a throwing setTimeout/clearTimeout stub
const nx = new MavenNexus();
nx.init({{}}, cx);
nx.client.runtimeRoot = root;
nx.client.helperBin = helperBin;
await nx.client.connect(["projects", "tasks", "health"]);
assert.equal(nx.client.isConnected(), true);
const snap = await nx.client.request("view.snapshot", {{ visible: [] }});
assert.equal(snap.projects.length, 1);

const comp = new MavenNexus();
comp.init({{}}, cx);
comp.client.runtimeRoot = root;
comp.client.helperBin = helperBin;
comp.client.scope = "ui.project";
comp.client.boundProjectId = projA;
await comp.client.connect();
assert.equal(comp.client.isConnected(), true);
const plist = await comp.client.request("project.list", {{}});
assert.equal(plist.items.length, 1);

// 2. Sweep expired pending RPC deadlines at start of _tick EVEN WHEN HIDDEN (window().visible === false)
nx.client.rpcTimeoutMs = 25;
comp.client.rpcTimeoutMs = 25;
const origNxWrite = nx.client._ws.write.bind(nx.client._ws);
const origCpWrite = comp.client._ws.write.bind(comp.client._ws);
nx.client._ws.write = async () => {{}};
comp.client._ws.write = async () => {{}};

const hungNx = nx.client.request("system.status", {{}}).then(() => "ok", (err) => String(err.message));
const hungCp = comp.client.request("project.list", {{}}).then(() => "ok", (err) => String(err.message));
assert.equal(nx.client.inFlight(), 1);
assert.equal(comp.client.inFlight(), 1);

await new Promise((r) => globalThis.setTimeout(r, 40));
globalThis.visible = false;
nx._tick(cx);
comp._tick(cx);

assert.match(await hungNx, /timed out after 25ms/i);
assert.match(await hungCp, /timed out after 25ms/i);
assert.equal(nx.client.inFlight(), 0);
assert.equal(comp.client.inFlight(), 0);

// 3. Restoring write & ensuring subsequent real RPC succeeds cleanly
globalThis.visible = true;
nx.client._ws.write = origNxWrite;
comp.client._ws.write = origCpWrite;
const pong = await nx.client.ping();
assert.equal(pong.type, "pong");
const cpPong = await comp.client.ping();
assert.equal(cpPong.type, "pong");

await comp.close();
await nx.close();
console.log("GPUI_NO_SETTIMEOUT_OK");
""",
                    encoding="utf-8",
                )
                res = subprocess.run([node_bin, str(runner)], env=os.environ.copy(), capture_output=True, text=True, timeout=20)
                self.assertEqual(res.returncode, 0, f"GPUI timer guard test failed:\nstdout={res.stdout}\nstderr={res.stderr}")
                self.assertIn("GPUI_NO_SETTIMEOUT_OK", res.stdout)

        # 4. Verify Settings view displays direct client.lastError in GPUI spec render
        herdr_bin = shutil.which("herdr-app")
        if herdr_bin is None:
            self.skipTest("herdr-app binary not installed")
        info = ui._templates_info("all")
        iso_home = self.root / "herdr-settings-err"
        shutil.copytree(Path(info["base_dir"]) / "mods", iso_home / "mods")
        shutil.copytree(Path(info["base_dir"]) / "layouts", iso_home / "layouts")
        shutil.copytree(Path(info["base_dir"]) / "themes", iso_home / "themes")
        env = {**os.environ, "HERDR_APP_HOME": str(iso_home)}
        nx_dir = iso_home / "mods" / "maven-nexus"
        (nx_dir / "main.js").rename(nx_dir / "orig_main.js")
        (nx_dir / "main.js").write_text(
            """
import { View } from "gpui-kit";
import { theme } from "herdr";
import MavenNexus from "./orig_main.js";
import { densityMetrics, renderSettingsView } from "./views.js";

export default class SettingsErrCheck extends View {
  init(p, cx) {
    this.nx = new MavenNexus();
    this.nx.init(p, cx);
    this.nx.client.status = "error";
    this.nx.client.lastError = "Start your local MAVEN service.";
  }
  render() {
    return renderSettingsView(this.nx, theme(), densityMetrics("comfortable"), {});
  }
}
""",
            encoding="utf-8",
        )
        spec_res = subprocess.run([herdr_bin, "check", str(nx_dir), "--print-spec"], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(spec_res.returncode, 0, f"Settings error spec check failed:\n{spec_res.stdout}\n{spec_res.stderr}")
        self.assertIn("Last error: Start your local MAVEN service.", spec_res.stdout)

    # ------------------------------------------------------------------
    # 9. Project reconciliation: launch, repeat, scope and rendered status
    # ------------------------------------------------------------------

    def test_project_ticket_reconciles_only_its_own_project_and_saved_view(self) -> None:
        with _LiveServiceHarness(self.root):
            mine, other = str(uuid4()), str(uuid4())
            hub = ui._ACTIVE_HUBS[self.root.resolve()]
            real, reached = hub.dispatch, []

            def dispatch(op, args):
                if op.startswith("reconcile."):
                    reached.append((op, args))
                    return {"seen": op}
                return real(op, args)

            async def flow() -> None:
                async def client(**ticket):
                    tkt = service.request(self.root, "ui.ticket", ticket)
                    ws = await ws_connect(tkt["url"])
                    await _auth_client(ws, tkt)

                    async def call(op, **args):
                        reply = await _rpc(ws, {"type": "req", "id": op, "op": op, "args": args})
                        return "ok" if reply["ok"] else reply["error"]["code"]
                    return ws, call

                ws, call = await client(scope="ui.project", project_id=mine)
                start = dict(id=str(uuid4()), session={})
                for allowed in (
                    ("reconcile.overview", {}),
                    ("reconcile.start", dict(start, project_id=mine, projects=[mine])),
                    ("reconcile.cancel", dict(id=start["id"], project_id=mine)),
                    ("ui.state.save", dict(project_id=mine, view_id=f"reconcile:{mine}", filters={"targets": {mine: {"name": "Lead"}}})),
                    ("ui.state.get", dict(view_id=f"reconcile:{mine}")),
                ):
                    self.assertEqual(await call(allowed[0], **allowed[1]), "ok", allowed)
                self.assertTrue(all(args["project_id"] == mine for _op, args in reached))
                count = len(reached)
                for op, args in (
                    ("reconcile.overview", dict(project_id=other)),
                    ("reconcile.start", dict(start, project_id=mine, projects=[other])),
                    ("reconcile.start", dict(start, project_id=mine, projects=[mine, other])),
                    ("reconcile.start", dict(start, project_id=mine, projects=[mine], all=True)),
                    ("reconcile.start", dict(start, project_id=mine, all=True)),
                    ("reconcile.start", dict(start, projects=[mine])),
                    ("reconcile.cancel", dict(id=start["id"])),
                    ("reconcile.cancel", dict(id=start["id"], project_id=other)),
                    ("ui.state.get", {}),
                    ("ui.state.get", dict(view_id="nexus")),
                    ("ui.state.get", dict(view_id="reconcile")),
                    ("ui.state.get", dict(view_id=f"reconcile:{other}")),
                    ("ui.state.save", dict(project_id=mine, view_id="nexus", filters={})),
                ):
                    with self.subTest(op=op, args=args):
                        self.assertEqual(await call(op, **args), "scope_violation")
                self.assertEqual(len(reached), count)
                await ws.close()

                ws, call = await client(scope="ui.read")
                self.assertEqual(await call("reconcile.overview"), "ok")
                for op in ("reconcile.start", "reconcile.cancel"):
                    self.assertEqual(await call(op, **start), "read_only_scope")
                await ws.close()

            hub.dispatch = dispatch
            try:
                asyncio.run(flow())
            finally:
                hub.dispatch = real

    def test_reconcile_starts_once_repeats_in_one_click_and_never_switches_session(self) -> None:
        if shutil.which("node") is None:
            self.skipTest("node not installed")
        base = ui._templates_dir() / "mods/maven-nexus"
        (self.root / "shim_kit.mjs").write_text("export const div = () => ({});\n", encoding="utf-8")
        (self.root / "shim_base.mjs").write_text(
            "export const h_flex = () => ({}), v_flex = h_flex, Input = {}, Scrollbar = {};\n"
            "export const ScrollHandle = { new: () => ({ release() {} }) };\n"
            "export const InputState = { new: () => ({ _v:'', value() { return this._v; }, on() {}, focus() {}, release() {} }) };\n", encoding="utf-8")
        (self.root / "shim_herdr.mjs").write_text(
            "export const agents = () => globalThis.testAgents, panes = () => [];\n"
            "export const run = (op, args) => globalThis.ran.push([op, args.terminal]);\n", encoding="utf-8")
        (self.root / "nx_protocol.mjs").write_text(
            "import { randomUUID } from 'node:crypto';\nexport const makeUuidV4 = () => randomUUID();\n", encoding="utf-8")
        (self.root / "views.mjs").write_text(
            (base / "views.js").read_text(encoding="utf-8").replace('from "gpui-kit"', 'from "./shim_kit.mjs"')
            .replace('from "gpui-base"', 'from "./shim_base.mjs"'), encoding="utf-8")
        _detail_modules(self.root)
        (self.root / "run.mjs").write_text('import assert from "node:assert/strict";\n'
            'import { arrive, beginDiscuss, closeDiscuss, openDiscuss } from "./discuss.js";\n'
            'import { batchState, cancelRun, loadReconcile, newReconcile, pollReconcile, reconcileJob, repeatRun, visibleProjects } from "./reconcile.js";\n'
            + _RECONCILE_FIXTURE + r"""
const pending = [];
const cx = { notify() {}, spawn(fn) { pending.push(Promise.resolve().then(() => fn(cx))); } };
const drain = async () => { while (pending.length) await pending.shift(); };
const refuse = text => { throw Object.assign(new Error(text), { code:"rejected" }); };
const row = extra => ({ device_id:"here", harness:"omp", session_id:"s-1", address:"t2", name:"Atlas lead", project_id:pid(1), project:"Project 1",
  group:"project", activity:"idle", disabled:null, ...extra });

// One saved view store survives between panels, like the service does.
const views = {};
function panel(data, { fixedProject = null, scope = "ui.read_write" } = {}) {
  const nx = { fixedProject, showArchived:false, discuss:null, discussions:[], polling:0, statusNotice:null, sent:[], data, sessions:[row()], activity:"health",
    currentActivity() { return this.activity; }, notifyViewport() {}, start:args => runOf(args.projects?.map(p => attempt(Number(p.slice(0, 8)), "waiting", { run:args.id })) || [], { id:args.id }) };
  nx.client = { sessionId:"ui", scope, isConnected:() => true, request:async (op, args) => {
    nx.sent.push([op, structuredClone(args)]);
    if (op === "ui.state.get") return { filters:structuredClone(views[args.view_id] || {}) };
    if (op === "ui.state.save") { views[args.view_id] = structuredClone(args.filters); return {}; }
    if (op === "reconcile.overview") return structuredClone(typeof nx.data === "function" ? nx.data() : nx.data);
    if (op === "discussion.sessions") return { sessions:typeof nx.sessions === "function" ? nx.sessions() : nx.sessions, machines:[], start:null };
    if (op === "reconcile.start") return nx.start(args);
    if (op === "reconcile.cancel") return runOf([attempt(1, "cancelled", { run:args.id })], { id:args.id, state:"cancelled", active:false });
    throw new Error(op);
  } };
  nx.reconcile = newReconcile(nx);
  return nx;
}
const ops = (nx, op) => nx.sent.filter(([o]) => o === op).map(([, a]) => a);
const pick = ({ device_id, harness, session_id, address, name } = row()) => ({ session:{ device_id, harness, session_id, address, name } });
const open = async (nx, p) => { openDiscuss(nx, p ? `reconcile-${p.project_id}` : "reconcile-all", reconcileJob(nx, p), cx); await drain(); };
globalThis.ran = [];
globalThis.testAgents = [{ address:"t2" }, { address:"box/t9" }];

let nx = panel(overview([project(1), project(2)]));
await loadReconcile(nx);
assert.equal(nx.reconcilePollAt, Infinity, "nothing active, nothing to poll");
const [p1, p2] = nx.reconcile.data.projects;

// Closing the picker starts nothing.
await open(nx, p1);
assert.deepEqual(ops(nx, "discussion.sessions"), [{ action:"reconcile", projects:[pid(1)] }]);
closeDiscuss(nx, cx);
await drain();
assert.equal(ops(nx, "reconcile.start").length, 0);
repeatRun(nx, p1, cx);
await drain();
assert.equal(ops(nx, "reconcile.start").length, 0, "no remembered session, no start");

// Choosing starts once, even when pressed twice, and goes to the session.
await open(nx, p1);
beginDiscuss(nx, pick(), cx);
beginDiscuss(nx, pick(), cx);
await drain();
assert.equal(ops(nx, "reconcile.start").length, 1);
assert.deepEqual(ops(nx, "reconcile.start")[0].projects, [pid(1)]);
assert.ok(!("items" in ops(nx, "reconcile.start")[0]));
assert.equal(nx.discuss, null);
assert.deepEqual(globalThis.ran, [["agent.focus", "t2"]]);
assert.equal(nx.reconcile.data.projects[0].latest.state, "waiting");
assert.ok(nx.reconcilePollAt < Infinity);

// Remembered per project and for All, across a restart of the panel. One click repeats with a new request.
nx = panel(overview([project(1), project(2)]));
await loadReconcile(nx);
assert.deepEqual(Object.keys(nx.reconcile.targets), [pid(1)]);
nx.reconcile.outcomes = false;
repeatRun(nx, p1, cx);
repeatRun(nx, p1, cx);
await drain();
assert.equal(ops(nx, "reconcile.start").length, 1);
assert.equal(nx.reconcile.outcomes, false, "one project's run leaves the hidden batch outcomes hidden");
assert.equal(ops(nx, "discussion.sessions")[0].device_id, "here");
repeatRun(nx, p2, cx);
await drain();
assert.equal(ops(nx, "reconcile.start").length, 1, "another project has no remembered session");
await open(nx, null);
assert.equal(ops(nx, "discussion.sessions").at(-1).all, true);
beginDiscuss(nx, pick(row({ session_id:"s-nexus" })), cx);
await drain();
assert.deepEqual([nx.reconcile.targets.all.session_id, nx.reconcile.targets[pid(1)].session_id], ["s-nexus", "s-1"]);

// Closed, replaced, disabled or unreachable: the picker returns with the reason and nothing starts.
for (const [sessions, reason] of [
  [[row({ session_id:"s-9", address:"t7" })], /closed/],
  [[row({ session_id:"s-9" })], /different conversation/],
  [[row({ disabled:"Works in Project 2, not Project 1." })], /Works in Project 2/],
  [() => refuse("That machine did not answer."), /did not answer/],
]) {
  nx = panel(overview([project(1)]));
  nx.sessions = sessions;
  await loadReconcile(nx);
  repeatRun(nx, p1, cx);
  await drain();
  assert.equal(nx.discuss.key, `reconcile-${pid(1)}`);
  assert.match(nx.discuss.reason, reason);
  assert.match(nx.discuss.reason, /Nothing was started/);
  assert.equal(ops(nx, "reconcile.start").length, 0);
}
// A session that fails the service's own check does the same.
nx = panel(overview([project(1)]));
await loadReconcile(nx);
nx.start = () => refuse("That session closed.");
repeatRun(nx, p1, cx);
await drain();
assert.match(nx.discuss.reason, /That session closed/);

// A lost reply is repeated with the same ID, from the row and from a reopened picker.
nx = panel(overview([project(1)]));
await loadReconcile(nx);
const answer = nx.start;
nx.start = () => { throw new Error("Request timed out"); };
repeatRun(nx, p1, cx);
await drain();
assert.match(nx.reconcile.notes.get(pid(1)), /cannot start twice/);
assert.equal(nx.discuss, null);
nx.start = answer;
repeatRun(nx, p1, cx);
await drain();
let [first, second] = ops(nx, "reconcile.start");
assert.deepEqual(first, second);
await open(nx, p1);
nx.start = () => { throw new Error("Disconnected"); };
beginDiscuss(nx, pick(), cx);
await drain();
assert.match(nx.discuss.error, /cannot start twice/);
closeDiscuss(nx, cx);
await open(nx, p1);
nx.start = answer;
beginDiscuss(nx, pick(), cx);
await drain();
[, , first, second] = ops(nx, "reconcile.start");
assert.equal(first.id, second.id);
assert.notEqual(first.id, ops(nx, "reconcile.start")[0].id, "a finished start is not replayed");

// An overlapping run is shown, not replaced, and does not change the remembered session.
nx = panel(overview([project(1)]));
await loadReconcile(nx);
nx.start = () => runOf([attempt(1, "running")], { existing:true, session_id:"s-other", address:"t5" });
repeatRun(nx, p1, cx);
await drain();
assert.match(nx.reconcile.notes.get(pid(1)), /no second one was started/);
assert.equal(nx.reconcile.targets[pid(1)].session_id, "s-1");

// A new session is focused and remembered once the service knows it.
globalThis.ran.length = 0;
nx = panel(overview([project(3)]));
await loadReconcile(nx);
nx.start = ({ id }) => runOf([attempt(3, "waiting", { run:id, session:null })], { id, address:null, session_id:null });
await open(nx, project(3));
beginDiscuss(nx, { new:{ folder:"w", harness:"agy" } }, cx);
await drain();
assert.equal(nx.reconcile.targets[pid(3)], undefined);
const id = ops(nx, "reconcile.start")[0].id;
nx.activity = "today";
nx.data = overview([project(3, { latest:attempt(3, "running", { run:id, session:session({ harness:"agy", address:"t8", session_id:"s-new" }) }) })]);
pollReconcile(nx, cx);
await drain();
assert.equal(nx.polling, 0);
assert.deepEqual(globalThis.ran, []);
globalThis.testAgents.push({ address:"t8" });
arrive(nx);
arrive(nx);
assert.deepEqual(globalThis.ran, [["agent.focus", "t8"]], "focused once, when its pane appears");
assert.equal(nx.reconcile.targets[pid(3)].session_id, "s-new");
const reads = nx.sent.length;
pollReconcile(nx, cx);
await drain();
assert.equal(nx.sent.length, reads, "no polling away from the view once the session is known");
cancelRun(nx, pid(3), id, cx);
await drain();
assert.deepEqual(ops(nx, "reconcile.cancel"), [{ id }]);

// More than 50 projects: search narrows the list, never the batch.
nx = panel(overview(Array.from({ length:60 }, (_, i) => project(i + 1, i > 57 ? { title:"Twin", workspace:{ path:`/work/twin-${i}`, device:"Mac" } } : {}))
  .concat(project(99, { state:"archived", archived:true }))));
await loadReconcile(nx);
assert.equal(visibleProjects(nx).length, 60);
nx.reconcile.input._v = "twin-58";
assert.deepEqual(visibleProjects(nx).map(p => p.project_id), [pid(59)]);
await open(nx, null);
beginDiscuss(nx, pick(row({ session_id:"s-nexus" })), cx);
await drain();
const batch = ops(nx, "reconcile.start")[0];
assert.equal(batch.all, true);
assert.ok(!("projects" in batch));
assert.match(reconcileJob(nx, null).title, /all 60 active/);
nx.reconcile.input._v = "";
nx.showArchived = true;
assert.equal(visibleProjects(nx).length, 61);

// A project panel keeps its scope and its own saved choice. A read-only viewer cannot start.
nx = panel(overview([project(1)]), { fixedProject:pid(1) });
await loadReconcile(nx);
assert.equal(nx.reconcile.targets[pid(1)], undefined);
await open(nx, p1);
beginDiscuss(nx, pick(), cx);
await drain();
assert.ok(nx.sent.every(([, a]) => a.project_id === pid(1)));
assert.ok(nx.sent.filter(([op]) => op.startsWith("ui.state")).every(([, a]) => a.view_id === `reconcile:${pid(1)}`));
nx = panel(overview([project(1)]), { scope:"ui.read" });
await loadReconcile(nx);
repeatRun(nx, p1, cx);
await drain();
assert.equal(ops(nx, "discussion.sessions").length + ops(nx, "reconcile.start").length, 0);

// Mixed outcomes are never a success, and a failed refresh keeps the last status.
const mixed = [attempt(1, "completed"), attempt(2, "skipped")];
assert.equal(batchState(runOf(mixed, { state:"completed", active:false })), "partial");
assert.equal(batchState(runOf(mixed.slice(0, 1), { state:"completed", active:false })), "completed");
nx.data = () => refuse("Profile is on hold.");
await loadReconcile(nx);
assert.equal(nx.reconcile.error, "Profile is on hold.");
assert.equal(nx.reconcile.data.projects.length, 1);
""", encoding="utf-8")
        done = subprocess.run(["node", "run.mjs"], cwd=self.root, capture_output=True, text=True, timeout=15)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_reconcile_and_capture_status_render(self) -> None:
        herdr_bin = shutil.which("herdr-app")
        if herdr_bin is None:
            self.skipTest("herdr-app binary not installed")
        home = self.root / "herdr-reconcile"
        for part in ("mods", "layouts", "themes"):
            shutil.copytree(ui._templates_dir() / part, home / part)
        nx_dir = home / "mods/maven-nexus"
        (nx_dir / "main.js").rename(nx_dir / "orig_main.js")
        (nx_dir / "main.js").write_text("""
import { View } from "gpui-kit";
import { v_flex, InputState, ScrollHandle } from "gpui-base";
import { theme } from "herdr";
import MavenNexus from "./orig_main.js";
import { densityMetrics, renderHealthView, setTextScale } from "./views.js";
""" + _RECONCILE_FIXTURE + r"""
const last = { finished_at:new Date(Date.now() - 7200000).toISOString(), device:"Mac", reviewed_through:"2026-12-29T18:00:00Z", session:session({ name:"", address:null, session_id:"01a2c986-feedbeef" }),
  counts:{ tasks_created:1, tasks_updated:2, proposals:1, conflicts:0, open_questions:3 }, coverage:coverage("current", { withheld:2 }) };
const behind = coverage("catching_up", { bytes_behind:13002342, sessions:[
  { harness:"omp", session_id:"01a2c986-abcdef12", state:"catching_up", bytes_behind:13002342, last_captured_at:last.finished_at, duplicates_skipped:2, excluded:1, recovering_until:900,
    gaps:[{ id:"g", reason:"oversized", detail:"One record is too large to buffer.", start:10, end:90 }], reason:null },
  { harness:"agy", session_id:"12345678-0000", state:"current", bytes_behind:0, last_captured_at:last.finished_at, gaps:[], reason:null },
  { harness:"omp", session_id:"01a2c986-99999999", state:"blocked", bytes_behind:2048, last_captured_at:null, gaps:[], reason:"Transcript permissions changed." }] });
const mixedRows = [attempt(1, "completed"), attempt(2, "partial", { detail:"History is still catching up." }), attempt(3, "failed"), attempt(4, "skipped"),
  attempt(5, "cancelled"), attempt(6, "not_confirmed"), attempt(7, "running"), attempt(8, "waiting")];
const rows = [
  project(1, { title:"Twin", last, coverage:behind, latest:attempt(1, "completed", { questions:["Accept the proposal?"] }) }),
  project(2, { title:"Twin", workspace:{ path:"/work/a/very/long/folder/name/that/does/not/fit/in/a/narrow/panel", device:"Box" }, latest:attempt(2, "partial", { detail:"History is still catching up." }) }),
  project(3, { latest:attempt(3, "waiting", { run:"solo", detail:"Waiting for its draft to be sent.", stale:true, session:session({ machine:"box", address:"box/t9" }) }) }),
  project(4, { error:"unavailable", coverage:null }), project(5, { state:"archived", archived:true, last }), project(6, { state:"paused" })];
export default class ReconcileScenes extends View {
  init(p, cx) {
    this.nx = new MavenNexus();
    this.nx.init(p, cx);
    this.input = InputState.new({ placeholder:"Search sessions" });
    this.scroll = ScrollHandle.new();
  }
  render() {
    const scene = (name, { rc, client, scale = 100, ...ctx } = {}) => {
      setTextScale(scale);
      const model = Object.assign(Object.create(this.nx), { snapshot:{ health:{ services:{ ui:"started" } } }, discuss:null, ...ctx });
      model.client = Object.assign(Object.create(this.nx.client), { isConnected:() => true, scope:"ui.read_write", ...client });
      model.reconcile = { ...this.nx.reconcile, at:Date.now(), targets:{}, data:overview(rows, { eligible:3 }), ...rc };
      return v_flex().child(`<<${name}>>`).child(renderHealthView(model, theme(), densityMetrics("comfortable")));
    };
    const target = session({ name:"Portfolio lead", machine:"box" });
    const many = Array.from({ length:60 }, (_, i) => project(i + 1));
    const job = { key:`reconcile-${pid(1)}`, action:"reconcile", projects:[pid(1)], title:"Reconcile Twin (00000001)", reason:"Atlas lead closed. Nothing was started. Choose a session.",
      input:this.input, scroll:this.scroll, checking:new Set(), showAll:true, machines:[], error:"",
      sessions:[{ ...session(), group:"project", project:"Twin", activity:"idle", disabled:null }, { ...session({ address:"t3", name:"Reviewer" }), group:"other", disabled:"Inbox Reviewer." }],
      start:{ title:"Twin", folders:[{ id:"w", path:"/work/p1" }], harnesses:["omp", "agy"], reason:null } };
    const done = runOf(mixedRows.slice(0, 4), { state:"completed", active:false, can_cancel:false });
    return v_flex().children([
      scene("portfolio", { rc:{ targets:{ all:target } } }),
      scene("archived", { showArchived:true }),
      scene("details", { rc:{ open:new Set([pid(1)]) } }),
      scene("picker", { discuss:job }),
      scene("batch", { rc:{ data:overview(rows, { batch:runOf(mixedRows, { state:"running" }) }) } }),
      scene("unreachable", { rc:{ targets:{ [pid(3)]:target }, data:overview([rows[2]], { batch:runOf([attempt(3, "running", { stale:true })], { state:"running" }) }) } }),
      scene("mixed", { rc:{ data:overview(rows, { batch:done }) } }),
      scene("many", { rc:{ data:overview(many) } }),
      scene("project", { fixedProject:pid(1), rc:{ data:overview(rows.slice(0, 1)) } }),
      scene("reader", { client:{ scope:"ui.read" }, rc:{ data:overview(rows, { batch:runOf(mixedRows) }) } }),
      scene("down", { rc:{ data:null, error:"MAVEN is on hold." } }),
      scene("narrow", { scale:140, panelWidth:240, rc:{ targets:{ all:target, [pid(1)]:target } } }),
      scene("end"),
    ]);
  }
}
""", encoding="utf-8")
        checked = subprocess.run([herdr_bin, "check", str(nx_dir), "--print-spec"], env={**os.environ, "HERDR_APP_HOME": str(home)},
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual(checked.returncode, 0, f"reconcile check failed:\n{checked.stdout[-3000:]}\n{checked.stderr}")
        spec = checked.stdout

        def scene(name):
            return spec.split(f"<<{name}>>", 1)[1].split("<<", 1)[0]

        def has(name, *needles):
            for needle in needles:
                self.assertIn(needle, scene(name), name)

        def lacks(name, *needles):
            for needle in needles:
                self.assertNotIn(needle, scene(name), name)

        has("portfolio", "Reconcile all (3)", "Portfolio lead · Runs on box", "Change session", "All covers 3 active projects",
            "ID 00000001", "ID 00000002", "/work/p1 · Mac", "Last reconciled: 2 hr ago · 20", " UTC", " · Mac",
            "Last reconciled: No verified run", "Latest attempt: Not started", "Partial", "History is still catching up.",
            "Last known state. box is not answering", "Open session", "Cancel", "SESSION CAPTURE", "Catching up", "12.4 MB not read yet",
            "Up to date · last captured 2 hr ago", "Blocked", "nothing captured yet", "Transcript permissions changed.",
            "Capture status unavailable for 1 project.", "OMP …abcdef12", "OMP …99999999", "recovering earlier history", "2 duplicates skipped", "1 private or tool entry left out", "ENABLED CAPABILITIES")
        lacks("portfolio", "(Archived)", f"Project ID: {'0' * 7}1")
        # The unreadable project says so, and never claims there was no run.
        row = scene("portfolio").split(':id[Str("reconcile-row-00000004', 1)[1].split(':id[Str("reconcile-row-', 1)[0]
        self.assertIn("Last reconciled: Unavailable", row)
        self.assertNotIn("No verified run", row)
        has("archived", "Project 5 (Archived)", "Archived projects are not reconciled.", "Reconcile all (3)")
        has("details", "Project ID: 00000001-0000-4000-8000-000000000000", "Success reviewed through: ", "Success session: Session feedbeef · OMP", "Question for you: Accept the proposal?", "2 items withheld by the sharing policy",
            "Success result: 1 missing task recovered · 2 tasks updated · 1 knowledge proposal · 0 conflicts · 3 open questions", "Unresolved gaps: 1", "bytes 10–90: One record is too large to buffer.", "Next step: ")
        has("picker", "Select session", "Reconcile Twin (00000001). Choosing a session starts it now.", "Atlas lead closed. Nothing was started.",
            "Inbox Reviewer.", "New OMP", "New Antigravity")
        has("batch", "Latest batch: 6 of 8 finished", "Waiting", "Running", "Partial", "Failed", "Skipped", "Cancelled", "Not confirmed", "Completed")
        lacks("batch", "Reconcile all (")
        # A machine that stopped answering does not lock its projects, or All, until it returns.
        has("unreachable", "Reconcile all (1)…", "is not answering", 'text "Reconcile"', "Portfolio lead · Runs on box", "Change session",
            "Open session", "Cancel")
        has("mixed", "Latest batch: 1 of 4 completed", "1 partial · 1 failed · 1 skipped · 1 completed")
        self.assertIn('text "Partial"', scene("mixed").split("Latest batch", 1)[0].rsplit("All covers", 1)[1])
        has("many", "Reconcile all (60)", "Showing 1–25 of 60 projects")
        has("project", "PROJECT RECONCILIATION", "Twin", "SESSION CAPTURE", "SESSION BOUNDARY")
        lacks("project", "Reconcile all", "All covers", "Search projects", "BACKGROUND SERVICES", "Machines")
        has("reader", "Read-only view", "Open session", "Details")
        lacks("reader", "Reconcile…", "Reconcile all (", 'text "Cancel"', "Change session")
        has("down", "Unavailable: MAVEN is on hold.")
        lacks("down", "No verified run")
        # Enlarged text in a narrow pane: rows grow with their text, controls wrap, and nothing is cut to one line.
        narrow = scene("narrow").split("PROJECT RECONCILIATION", 1)[1].split("SESSION BOUNDARY", 1)[0]
        self.assertIn(".text_size[Number(16.1)]", narrow)
        self.assertNotIn(".truncate", narrow)
        self.assertNotIn(".overflow_hidden", narrow)
        self.assertNotIn("absolute", narrow)
        self.assertEqual([line.strip()[:40] for line in narrow.splitlines() if ".h[" in line and "Input" not in line], [])
        for line in narrow.splitlines():
            if ':id[Str("reconcile-row-' in line:
                self.assertIn(".flex_none", line)
        self.assertNotIn("[object Object]", spec)
        self.assertNotIn("undefined", spec)


if __name__ == "__main__":
    unittest.main()
