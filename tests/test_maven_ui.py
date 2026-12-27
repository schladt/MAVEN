"""Focused integration tests for MAVEN websockets.asyncio UI adapter, live Store.restrict epochs, daily workflows, and Herdr mods."""
from __future__ import annotations

import asyncio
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

from tools.maven import service, ui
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
export const Input = {};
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
  renderHealthView({ client, snapshot: { instance_id: "ui-1", health } }, {}, densityMetrics("compact"));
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
                service.request(self.root, "ui.ticket", {"scope": "ui.companion", "project_id": None})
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

                # Wire allowlist checks: ui.discuss.receipt & stale inventory.list MUST be rejected;
                # real inventory.health / inventory.global.view MUST succeed!
                async with ws_connect(url) as ws:
                    await _auth_client(ws, tkt)
                    for blocked in ("ui.discuss.receipt", "inventory.list", "inbox.approve", "inbox.execute", "shell.exec"):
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
                tkt_comp = service.request(self.root, "ui.ticket", {"scope": "ui.companion", "project_id": proj_a})
                tkt_nx = service.request(self.root, "ui.ticket", {})

                async with ws_connect(tkt_comp["url"]) as ws_comp, ws_connect(tkt_nx["url"]) as ws_nx:
                    await _auth_client(ws_comp, tkt_comp)
                    await _auth_client(ws_nx, tkt_nx)

                    # Subscribe Nexus at live sequence so we can verify subscriber invalidation on Store.restrict()
                    snap0 = await _rpc(ws_nx, {"type": "req", "id": "sn0", "op": "view.snapshot", "args": {}})
                    self.assertEqual(snap0["result"]["policy_epoch"], 0)
                    sub_nx = await _rpc(ws_nx, {"type": "subscribe", "id": "sub0", "projections": ["tasks"], "sequence": snap0["result"]["sequence"]})
                    self.assertTrue(sub_nx["ok"])

                    # Epoch 0: companion writes task, Nexus saves draft + discuss handoff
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

                    # Persist UI draft + discuss handoff at epoch 0
                    self.assertTrue((await _rpc(ws_nx, {
                        "type": "req", "id": "d1", "op": "ui.state.save",
                        "args": {
                            "view_id": "nexus", "activity": "inbox", "project_id": proj_a,
                            "selection": [{"id": task_a, "row": 1}], "pinned_ids": [task_a],
                            "draft": {"title": "Sensitive unsent draft"},
                        },
                    }))["ok"])
                    prev = await _rpc(ws_nx, {
                        "type": "req", "id": "d2", "op": "ui.discuss.preview",
                        "args": {"target_kind": "nexus", "selection_ids": [task_a], "note": "Sensitive note"},
                    })
                    disc_req_id = f"disc-{uuid4()}"
                    handoff = await _rpc(ws_nx, {
                        "type": "req", "id": "d3", "op": "ui.discuss.request",
                        "args": {
                            "request_id": disc_req_id, "target_kind": "nexus",
                            "selection_ids": [task_a], "note": "Sensitive note",
                            "expected_preview_digest": prev["result"]["preview_digest"],
                        },
                    })
                    self.assertTrue(handoff["ok"])
                    handoff_id = handoff["result"]["handoff_id"]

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

                    # 4. Persisted ui_discuss_handoffs scrubbed, request_id retained -> replay refused
                    disc_replay = await _rpc(ws_nx, {
                        "type": "req", "id": "d5", "op": "ui.discuss.request",
                        "args": {
                            "request_id": disc_req_id, "target_kind": "nexus",
                            "selection_ids": [task_a], "note": "Sensitive note",
                            "expected_preview_digest": prev["result"]["preview_digest"],
                        },
                    })
                    self.assertFalse(disc_replay["ok"])
                    self.assertIn("invalidated", disc_replay["error"]["message"].lower())

                    # 5. Direct native ui.handle receipt refused after withdrawal AND after expiry
                    s2 = Store(self.root)
                    try:
                        row = s2.db.execute(
                            "SELECT request_id, input_digest, note, selection_json, status FROM ui_discuss_handoffs WHERE handoff_id = ?",
                            (handoff_id,),
                        ).fetchone()
                        self.assertEqual(row["request_id"], disc_req_id)
                        self.assertEqual(len(row["input_digest"]), 64)
                        self.assertEqual(row["note"], "")
                        self.assertEqual(row["selection_json"], "[]")
                        self.assertEqual(row["status"], "withdrawn")

                        with self.assertRaises(ValueError) as ctx_w:
                            ui.handle(s2, "ui.discuss.receipt", {
                                "handoff_id": handoff_id, "source": "omp",
                                "loaded_ids": [task_a], "row_numbers": [1], "status": "loaded",
                            })
                        self.assertIn("withdrawn", str(ctx_w.exception).lower())

                        # Verify native receipt works for valid unexpired same-epoch handoff, and refuses expired
                        prev2 = ui.handle(s2, "ui.discuss.preview", {"target_kind": "nexus", "selection_ids": [task_a]})
                        h_ok = ui.handle(s2, "ui.discuss.request", {
                            "request_id": f"disc-ok-{uuid4()}", "target_kind": "nexus",
                            "selection_ids": [task_a], "expected_preview_digest": prev2["preview_digest"],
                        })
                        rcpt = ui.handle(s2, "ui.discuss.receipt", {
                            "handoff_id": h_ok["handoff_id"], "source": "omp",
                            "loaded_ids": [task_a], "row_numbers": [1], "status": "loaded",
                        })
                        self.assertEqual(rcpt["status"], "loaded")

                        h_exp = ui.handle(s2, "ui.discuss.request", {
                            "request_id": f"disc-exp-{uuid4()}", "target_kind": "nexus",
                            "selection_ids": [task_a], "expected_preview_digest": prev2["preview_digest"], "ttl": 10,
                        })
                        with s2.transaction():
                            s2.db.execute("UPDATE ui_discuss_handoffs SET expires_at = ? WHERE handoff_id = ?", (int(time.time()) - 5, h_exp["handoff_id"]))
                        with self.assertRaises(ValueError) as ctx_e:
                            ui.handle(s2, "ui.discuss.receipt", {
                                "handoff_id": h_exp["handoff_id"], "source": "omp",
                                "loaded_ids": [task_a], "row_numbers": [1], "status": "loaded",
                            })
                        self.assertIn("expired", str(ctx_e.exception).lower())
                    finally:
                        s2.close()

            asyncio.run(_epoch_flow())

    # ------------------------------------------------------------------
    # 4. Live Daily Work over Runtime.ui_call: Frozen Inbox, Bulk Decide,
    #    Inbox Preview, Calendar Overlays/Hide Mirrors, Task Due/Blocker/Reopen/Focus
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
        with _LiveServiceHarness(self.root, extensions=maven_nexus.adapters()):
            service.request(self.root, "project.save", {
                "project_id": proj_a, "id": proj_a, "data": {"title": "Daily Ops", "state": "active"},
                "expected": None, "request_id": f"p-{uuid4()}",
            })

            async def _daily_flow() -> None:
                tkt = service.request(self.root, "ui.ticket", {})
                async with ws_connect(tkt["url"]) as ws:
                    await _auth_client(ws, tkt)

                    # 1. Open frozen Inbox with pagination (page 1 & page 2, page_size=2 -> 3 pages total)
                    opened = await _rpc(ws, {"type": "req", "id": "in1", "op": "inbox.open", "args": {"page": 1, "page_size": 2}})
                    self.assertTrue(opened["ok"], f"inbox.open failed: {opened}")
                    review = opened["result"]
                    self.assertEqual(review["pagination"]["page"], 1)
                    self.assertEqual(review["pagination"]["total"], 5)
                    self.assertEqual(review["pagination"]["total_pages"], 3)
                    self.assertTrue(review["pagination"]["has_more"])
                    rows_p1 = review["rows"]
                    self.assertEqual([str(r["number"]) for r in rows_p1], ["1", "2"])

                    page2 = await _rpc(ws, {"type": "req", "id": "in1b", "op": "inbox.open", "args": {"review_id": review["review_id"], "page": 2, "page_size": 2}})
                    self.assertTrue(page2["ok"])
                    rows_p2 = page2["result"]["rows"]
                    self.assertEqual([str(r["number"]) for r in rows_p2], ["3", "4"])

                    # 1b. Cross-page multi-select for Discuss using actual inbox_row ID (review_id + "|" + row.key):
                    # Select row #2 (page 1) and row #4 (page 2) -> structured row MUST be integers 2 and 4 (NOT rank 1, 2!)
                    rec2_id = f"{review['review_id']}|{rows_p1[1]['key']}"
                    rec4_id = f"{review['review_id']}|{rows_p2[1]['key']}"

                    # Global Inbox discuss MUST route to Nexus only (target_kind="project" rejected)
                    bad_target = await _rpc(ws, {
                        "type": "req", "id": "in-bad-t", "op": "ui.discuss.preview",
                        "args": {"target_kind": "project", "project_id": "nexus:inbox", "selection_ids": [rec2_id]},
                    })
                    self.assertFalse(bad_target["ok"])

                    disc_prev = await _rpc(ws, {
                        "type": "req", "id": "in-dp1", "op": "ui.discuss.preview",
                        "args": {"target_kind": "nexus", "selection_ids": [rec2_id, rec4_id], "note": "Review #2 and #4"},
                    })
                    self.assertTrue(disc_prev["ok"], f"ui.discuss.preview failed: {disc_prev}")
                    dp = disc_prev["result"]
                    self.assertEqual(dp["selection_ids"], [rec2_id, rec4_id])
                    self.assertEqual([e["row"] for e in dp["selection"]], [2, 4])
                    self.assertTrue(all(type(e["row"]) is int for e in dp["selection"]))
                    self.assertTrue(all(set(e.keys()) == {"id", "kind", "project_id", "revision", "row"} for e in dp["selection"]))
                    self.assertEqual(dp["row_numbers"], [2, 4])

                    # Stage read-only discuss handoff & verify frozen selection_json contract in SQLite
                    disc_req = await _rpc(ws, {
                        "type": "req", "id": "in-dr1", "op": "ui.discuss.request",
                        "args": {
                            "request_id": f"disc-in-{uuid4()}",
                            "target_kind": "nexus",
                            "selection_ids": [rec2_id, rec4_id],
                            "note": "Review #2 and #4",
                            "expected_preview_digest": dp["preview_digest"],
                        },
                    })
                    self.assertTrue(disc_req["ok"], f"ui.discuss.request failed: {disc_req}")
                    self.assertEqual(disc_req["result"]["selection_ids"], [rec2_id, rec4_id])
                    self.assertEqual([e["row"] for e in disc_req["result"]["selection"]], [2, 4])
                    captured["discuss_preview"] = dp

                    # Verify DB selection_json matches frozen memory-worker contract
                    sdb = Store(self.root)
                    try:
                        db_row = sdb.db.execute(
                            "SELECT selection_json FROM ui_discuss_handoffs WHERE handoff_id = ?",
                            (disc_req["result"]["handoff_id"],),
                        ).fetchone()
                        stored_sel = json.loads(db_row["selection_json"])
                        self.assertEqual(stored_sel, dp["selection"])
                        self.assertEqual([e["row"] for e in stored_sel], [2, 4])
                        # Internal receipt still works against structured selection_json
                        rcpt = ui.handle(sdb, "ui.discuss.receipt", {
                            "handoff_id": disc_req["result"]["handoff_id"],
                            "source": "omp",
                            "loaded_ids": [rec2_id, rec4_id],
                            "row_numbers": [2, 4],
                            "status": "loaded",
                        })
                        self.assertEqual(rcpt["status"], "loaded")
                    finally:
                        sdb.close()

                    # 2. Bulk decisions by stable numbers: mark-read + trash + associate project
                    dec1 = await _rpc(ws, {
                        "type": "req", "id": "in2", "op": "inbox.decide",
                        "args": {
                            "review_id": review["review_id"],
                            "numbers": ["1", "2"],
                            "read_state": "read",
                            "action": "trash",
                            "add_projects": [proj_a],
                            "request_id": f"dec-{uuid4()}",
                        },
                    })
                    self.assertTrue(dec1["ok"], f"inbox.decide failed: {dec1}")

                    # Stale preview MUST be rejected after row #2 revision changed via inbox.decide!
                    stale_disc = await _rpc(ws, {
                        "type": "req", "id": "in-stale", "op": "ui.discuss.request",
                        "args": {
                            "request_id": f"disc-stale-{uuid4()}",
                            "target_kind": "nexus",
                            "selection_ids": [rec2_id, rec4_id],
                            "note": "Review #2 and #4",
                            "expected_preview_digest": dp["preview_digest"],
                        },
                    })
                    self.assertFalse(stale_disc["ok"], "Stale preview digest must be rejected after inbox_row revision changed")

                    # Reload frozen review page 1: row numbers remain stable "1", "2" with project associated
                    reloaded = await _rpc(ws, {"type": "req", "id": "in3", "op": "inbox.open", "args": {"review_id": review["review_id"], "page": 1, "page_size": 2}})
                    self.assertTrue(reloaded["ok"])
                    rrows = reloaded["result"]["rows"]
                    self.assertEqual([str(r["number"]) for r in rrows], ["1", "2"])
                    self.assertIn(proj_a, rrows[0]["project_ids"])

                    # 3. Preview planned effects (owner control required externally; no approval or execution!)
                    prev = await _rpc(ws, {
                        "type": "req", "id": "in4", "op": "inbox.preview",
                        "args": {"review_id": review["review_id"], "numbers": ["1", "2"]},
                    })
                    self.assertTrue(prev["ok"], f"inbox.preview failed: {prev}")
                    self.assertGreaterEqual(prev["result"]["effect_count"], 2)
                    self.assertEqual(len(prev["result"]["preview_digest"]), 64)
                    captured["inbox_review"] = reloaded["result"]
                    captured["inbox_preview"] = prev["result"]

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
        for mod_name in ("maven-nexus", "maven-companion"):
            r = subprocess.run([herdr_bin, "check", str(iso_home / "mods" / mod_name)], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, f"{mod_name} check failed: {r.stdout}\n{r.stderr}")

        # Verify materialized spec with real captured daily-work state (zero raw JSON / [object Object])
        nx_dir = iso_home / "mods" / "maven-nexus"
        (nx_dir / "main.js").rename(nx_dir / "orig_main.js")
        (nx_dir / "main.js").write_text(
            f"""
import {{ View }} from "gpui-kit";
import {{ v_flex }} from "gpui-base";
import {{ theme }} from "herdr";
import MavenNexus from "./orig_main.js";
import {{ densityMetrics, renderTodayView, renderInboxView, renderCalendarView, renderProjectsView, renderHealthView, renderDiscussBanner }} from "./views.js";

const DATA = {json.dumps(captured)};

export default class DailySpecCheck extends View {{
  init(p, cx) {{
    this.nx = new MavenNexus();
    this.nx.init(p, cx);
    this.nx.snapshot = DATA.snapshot;
    this.nx.inboxReview = DATA.inbox_review;
    this.nx.inboxEffectPreview = DATA.inbox_preview;
    this.nx.discussPreview = DATA.discuss_preview;
    this.nx.selectedInboxNumbers = new Set(["1", "2"]);
    this.nx.calendarSources = DATA.cal_sources;
    this.nx.calendarRows = DATA.cal_rows;
    this.nx.calHideMirrors = false;
    this.nx.focusItems = DATA.focus_items;
    this.nx.editingTaskId = DATA.snapshot.tasks[0]?.id ?? null;
  }}
  render() {{
    const t = theme();
    const m = densityMetrics("comfortable");
    return v_flex().size_full()
      .child(renderDiscussBanner(this.nx, t, m))
      .child(renderTodayView(this.nx, t, m))
      .child(renderInboxView(this.nx, t, m))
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
            "Unpin",
            "FROZEN SET",
            "Page 1 of 3",
            "← Previous",
            "Next →",
            "Discuss in Nexus",
            "rows [#2, #4]",
            "Mark Read",
            "Trash",
            "Associate Project",
            "OWNER CONTROL REQUIRED · PREVIEW ONLY",
            "Not approved, not executed, and not verified",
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

            # 2. Never stage partial or ambiguous handoffs
            prev_partial = ui.handle(store, "ui.discuss.preview", {
                "target_kind": "nexus",
                "selection_ids": [unique_task, "sec-1"],
                "row_numbers": {unique_task: 7},
            })
            with self.assertRaises(ValueError) as ctx_p:
                ui.handle(store, "ui.discuss.request", {
                    "request_id": f"part-{uuid4()}",
                    "target_kind": "nexus",
                    "selection_ids": [unique_task, "sec-1"],
                    "row_numbers": {unique_task: 7},
                    "expected_preview_digest": prev_partial["preview_digest"],
                })
            self.assertIn("partial", str(ctx_p.exception).lower())

            prev_amb = ui.handle(store, "ui.discuss.preview", {
                "target_kind": "nexus",
                "selection_ids": [shared_id],
            })
            with self.assertRaises(ValueError) as ctx_a:
                ui.handle(store, "ui.discuss.request", {
                    "request_id": f"amb-{uuid4()}",
                    "target_kind": "nexus",
                    "selection_ids": [shared_id],
                    "expected_preview_digest": prev_amb["preview_digest"],
                })
            self.assertIn("ambiguous", str(ctx_a.exception).lower())

            # 3. Valid task preview -> request preserves integer row=7 in selection_json & rejects stale revision
            prev_ok = ui.handle(store, "ui.discuss.preview", {
                "target_kind": "project",
                "project_id": p1,
                "selection_ids": [unique_task],
                "row_numbers": {unique_task: 7},
            })
            self.assertEqual(prev_ok["selection"][0]["row"], 7)
            self.assertEqual(prev_ok["selection_ids"], [unique_task])
            staged = ui.handle(store, "ui.discuss.request", {
                "request_id": f"ok-{uuid4()}",
                "target_kind": "project",
                "project_id": p1,
                "selection_ids": [unique_task],
                "row_numbers": {unique_task: 7},
                "expected_preview_digest": prev_ok["preview_digest"],
            })
            self.assertEqual(staged["selection"][0]["row"], 7)
            self.assertEqual(staged["selection_ids"], [unique_task])

            linked = {"project_id": p2, "kind": "task", "id": shared_id}
            store.put(p1, "task", "linked", {"title": "Mixed", "_scope": {"records": [linked]}},
                      expected=None, request_id=str(uuid4()))
            store.restrict("record", linked, destinations=["model"])
            self.assertEqual(ui.handle(store, "ui.context.resolve", {"selection_ids": ["linked"]})["count"], 1)
            restricted = ui.handle(store, "ui.discuss.preview", {"selection_ids": ["linked"]})
            self.assertFalse(restricted["selection"])
            with self.assertRaises(ValueError):
                ui.handle(store, "ui.discuss.request", {
                    "selection_ids": ["linked"], "request_id": str(uuid4()),
                    "expected_preview_digest": restricted["preview_digest"],
                })

            # Mutate task revision -> old preview_digest is now stale and rejected
            store.put(p1, "task", unique_task, {"title": "Edited", "state": "in_progress", "priority": 1},
                      expected=prev_ok["selection"][0]["revision"], request_id=f"r-{uuid4()}")
            with self.assertRaises(ValueError):
                ui.handle(store, "ui.discuss.request", {
                    "request_id": f"stale-{uuid4()}",
                    "target_kind": "project",
                    "project_id": p1,
                    "selection_ids": [unique_task],
                    "row_numbers": {unique_task: 7},
                    "expected_preview_digest": prev_ok["preview_digest"],
                })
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
            cp_proto = (base / "maven-companion" / "protocol.js").read_text(encoding="utf-8")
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
            for fname, src in (("nx_protocol.mjs", nx_proto), ("cp_protocol.mjs", cp_proto)):
                patched = (
                    src.replace('from "herdr"', 'from "./shim_herdr.mjs"')
                    .replace('from "websocket"', 'from "./shim_ws.mjs"')
                    .replace('from "crypto"', 'from "node:crypto"')
                )
                (harness_dir / fname).write_text(patched, encoding="utf-8")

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
import {{ CompanionClient }} from "./cp_protocol.mjs";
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

const comp = new CompanionClient({{ runtimeRoot: root, helperBin, projectId: projA }});
await comp.connect();
assert.equal(comp.isConnected(), true);
const tasksA = await comp.request("task.list", {{ project_id: projA }});
assert.equal(tasksA.items.length, 1);
let rejectedCross = false;
try {{
  await comp.request("task.list", {{ project_id: projB }});
}} catch (err) {{
  rejectedCross = String(err.message).toLowerCase().includes("companion");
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


            # 4. Headless JS UI-method exercise of maven-nexus/main.js (Next/Previous pagination,
            #    review_id|row.key cross-page multi-select, Nexus-only Discuss preview/request, focus pin/unpin)
            try:
                import maven_nexus as _nh  # type: ignore[import-not-found]
                from maven_nexus import vault as _vm
                js_ui_root = self.root / "js-ui-live"
                js_ui_root.mkdir(mode=0o700)
                s_js = Store(js_ui_root)
                try:
                    s_js.put(proj_a, "project", proj_a, {"title": "JS Alpha", "state": "active"}, expected=None, request_id=f"jp-{uuid4()}")
                    s_js.put(proj_a, "task", task_a, {"title": "JS Task", "state": "open", "priority": 2}, expected=None, request_id=f"jt-{uuid4()}")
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
                with _LiveServiceHarness(js_ui_root, extensions=_nh.adapters()):
                    nx_main_src = (base / "maven-nexus" / "main.js").read_text(encoding="utf-8")
                    nx_views_src = (base / "maven-nexus" / "views.js").read_text(encoding="utf-8")
                    (harness_dir / "shim_kit.mjs").write_text(
                        "export class View {}\nexport function div() { return {}; }\n", encoding="utf-8"
                    )
                    (harness_dir / "shim_base.mjs").write_text(
                        """
export function h_flex() { return {}; }
export function v_flex() { return {}; }
export const ScrollHandle = { new: () => ({}) };
export const Input = { new: () => ({}) };
export const InputState = { new: (o = {}) => ({ _v: o.value || "", value() { return this._v; }, on() {}, release() {} }) };
""",
                        encoding="utf-8",
                    )
                    (harness_dir / "shim_herdr_ui.mjs").write_text(
                        """
export { exec, home } from "./shim_herdr.mjs";
export function checking() { return true; }
export function agents() { return []; }
export function spaces() { return []; }
export function layout() { return {}; }
export function layoutOptions() { return {}; }
export function props() { return {}; }
export function run() {}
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
                    (harness_dir / "companion.mjs").write_text(
                        (base / "maven-companion" / "main.js").read_text(encoding="utf-8")
                        .replace('from "gpui-kit"', 'from "./shim_kit.mjs"')
                        .replace('from "gpui-base"', 'from "./shim_base.mjs"')
                        .replace('from "herdr"', 'from "./shim_herdr_ui.mjs"')
                        .replace('from "./protocol.js"', 'from "./cp_protocol.mjs"'),
                        encoding="utf-8",
                    )
                    ui_js_path = harness_dir / "run_ui_methods.mjs"
                    ui_js_path.write_text(
                        f"""
import assert from "node:assert/strict";
import MavenNexus from "./main.mjs";
import Companion from "./companion.mjs";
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

// 1. Open frozen inbox page 1 (pageSize=2), select row #2, navigate Next -> page 2, select row #4
view.inboxPageSize = 2;
view.openFrozenInbox(cx);
await drain();
assert.equal(view.inboxReview.pagination.page, 1);
assert.equal(view.inboxReview.pagination.total_pages, 2);
const r2 = view.inboxReview.rows[1];
const r2Id = `${{view.inboxReview.review_id}}|${{r2.key}}`;
view.toggleInboxRow(r2Id, String(r2.number), cx);

view.goInboxPage(2, cx);
await drain();
assert.equal(view.inboxReview.pagination.page, 2);
const r4 = view.inboxReview.rows[1];
const r4Id = `${{view.inboxReview.review_id}}|${{r4.key}}`;
view.toggleInboxRow(r4Id, String(r4.number), cx);

// Go Previous -> page 1; multi-select preserved across pages
view.goInboxPage(1, cx);
await drain();
assert.equal(view.inboxReview.pagination.page, 1);
assert.deepEqual([...view.selectedInboxRecordIds], [r2Id, r4Id]);

// 2. Global Inbox Discuss preview -> confirm read-only handoff (actual stored row numbers 2 and 4!)
view.previewInboxDiscuss(cx);
await drain();
assert.equal(view.discussPreview.target_kind, "nexus");
assert.deepEqual(view.discussPreview.row_numbers, [2, 4]);
view.confirmDiscuss(cx);
await drain();
assert.equal(view.discussHandoff.status, "requested");
assert.deepEqual(view.discussHandoff.selection.map(s => s.row), [2, 4]);

// 3. Focus pin + unpin via focus.save active:false (no deletion)
view.pinFocusTask({{ project_id: projA, id: taskA, data: {{ title: "JS Task" }} }}, cx);
await drain();
assert.equal(view.focusItems.filter(f => f.data?.active !== false).length, 1);
view.unpinFocusTask(view.focusItems[0], cx);
await drain();
assert.equal(view.focusItems.length, 1);
assert.equal(view.focusItems[0].data.active, false);

// The project pane must recover independently after an interrupted socket.
const companion = new Companion();
companion.init({{}}, cx);
setShared("maven.companion.selected_project", projA);
companion.client.runtimeRoot = root;
companion.client.helperBin = helperBin;
companion._tick(cx);
await drain();
assert.equal(companion.tasks[0].data.title, "JS Task");
const prior = companion.client.sessionId;
globalThis.visible = false;
companion._tick(cx);
view._tick(cx);
await companion.client.rebind(projA);
const task = companion.tasks[0];
await view.client.request("task.save", {{
  project_id: projA, id: taskA, expected: task.revision, request_id: "resume-task",
  data: {{ ...task.data, title: "Updated while hidden" }}
}});
setShared("maven.nexus.activity", "projects");
globalThis.visible = true;
view._tick(cx);
companion._tick(cx);
await drain();
assert.notEqual(companion.client.sessionId, prior);
assert.equal(companion.tasks[0].data.title, "Updated while hidden");
assert.equal(view.snapshot.tasks[0].data.title, "Updated while hidden");
await companion.close();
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
    #    Companion Scope Guards & Disposable GPUI Spec Render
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
                "data": {"title": "Verify transport health", "state": "open", "priority": 1},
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
                tkt_comp = service.request(self.root, "ui.ticket", {"scope": "ui.companion", "project_id": proj_a})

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
                            "data": {"title": "Runbook Note", "body": "Verify peer routes before sync.", "status": "proposed"},
                            "expected": None, "request_id": f"kn-{uuid4()}",
                        },
                    })
                    self.assertTrue(ks["ok"], f"knowledge.save failed: {ks}")

                    kl = await _rpc(ws_nx, {"type": "req", "id": "k2", "op": "knowledge.list", "args": {"project_id": proj_a}})
                    self.assertTrue(kl["ok"])
                    self.assertEqual(len(kl["result"]["items"]), 1)

                    ig = await _rpc(ws_nx, {"type": "req", "id": "i1", "op": "inventory.global.view", "args": {}})
                    self.assertTrue(ig["ok"])
                    self.assertEqual(ig["result"]["unique_asset_count"], 1)

                    ip = await _rpc(ws_nx, {"type": "req", "id": "i2", "op": "inventory.project.view", "args": {"project_id": proj_a}})
                    self.assertTrue(ip["ok"])
                    self.assertEqual(len(ip["result"]["assets"]), 1)

                    ih = await _rpc(ws_nx, {"type": "req", "id": "i3", "op": "inventory.health", "args": {}})
                    self.assertTrue(ih["ok"])

                    # 3. Activity & Undo (wire MUST reject undo apply with 'preview' token!)
                    ch = await _rpc(ws_nx, {"type": "req", "id": "a1", "op": "changes.read", "args": {"sequence": 0, "wait": 0}})
                    self.assertTrue(ch["ok"])
                    self.assertGreaterEqual(len(ch["result"]["items"]), 3)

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

                    initial = await _rpc(ws_nx, {"type": "req", "id": "s8", "op": "secret.access.get", "args": {}})
                    self.assertEqual(initial["result"], {"mode": "unconfigured", "vaults": []})
                    restricted = {"mode": "restricted", "vaults": ["a" * 26]}
                    saved = await _rpc(ws_nx, {"type": "req", "id": "s9", "op": "secret.access.set",
                                               "args": dict(restricted, expected=initial["result"], request_id=str(uuid4()))})
                    self.assertEqual(saved["result"], restricted)

                    # 5. Companion Scope Guards on New Ops
                    c_know_ok = await _rpc(ws_comp, {"type": "req", "id": "c1", "op": "knowledge.list", "args": {"project_id": proj_a}})
                    self.assertTrue(c_know_ok["ok"])
                    c_inv_ok = await _rpc(ws_comp, {"type": "req", "id": "c2", "op": "inventory.project.view", "args": {"project_id": proj_a}})
                    self.assertTrue(c_inv_ok["ok"])
                    for bad_op, bad_args in (
                        ("knowledge.list", {"project_id": proj_b}),
                        ("inventory.project.view", {"project_id": proj_b}),
                        ("inventory.global.view", {}),
                        ("machine.list", {}),
                        ("peer.status", {}),
                        ("secret.os_store.status", {}),
                        ("secret.access.get", {}),
                        ("secret.access.set", {"mode": "full", "vaults": [], "request_id": str(uuid4())}),
                    ):
                        bad_res = await _rpc(ws_comp, {"type": "req", "id": f"cb-{bad_op}", "op": bad_op, "args": bad_args})
                        self.assertFalse(bad_res["ok"], f"Companion must not execute {bad_op} with {bad_args}")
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
                        "inventory_health": ih["result"],
                        "changes": ch["result"]["items"],
                        "task_history": th["result"]["items"],
                        "task_target": {"project_id": proj_a, "kind": "task", "id": task_a},
                        "access": saved["result"],
                        "settings_data": {
                            "skills": sk["result"].get("items", []),
                            "rules": rl["result"].get("items", []),
                            "recoveryAuthority": ra["result"],
                            "secretStoreStatus": ss["result"],
                            "templatesInfo": ti["result"],
                        },
                    })

            asyncio.run(_ops_flow())

        # Render ALL new views + MavenCompanion through isolated HERDR_APP_HOME herdr-app check --print-spec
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
  renderKnowledgeView,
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
    this.nx.knowledgeResults = DATA.knowledge_list;
    this.nx.inventoryGlobal = DATA.inventory_global;
    this.nx.inventoryProjectView = DATA.inventory_project;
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
    this.nx._showAccess(DATA.access);
  }}
  render() {{
    const t = theme();
    const m = densityMetrics("comfortable");
    return v_flex().size_full()
      .child(renderKnowledgeView(this.nx, t, m))
      .child(renderMachinesView(this.nx, t, m))
      .child(renderActivityView(this.nx, t, m))
      .child(renderSettingsView(this.nx, t, m, {{ density: "comfortable", nexus_panel: "side", sidebar_button: "rail" }}));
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
            "architecture.md",
            "Runbook Note",
            "ENROLLED MACHINES",
            "DIAGNOSTICS (READ-ONLY)",
            "PEER TRANSPORT & REPLICATION",
            "UNDO PREVIEW ONLY",
            "maven --root <data-directory> call activity.undo",
            "REVISION HISTORY",
            "RECENT STORE ACTIVITY",
            "RUNTIME CONNECTION",
            "1Password access",
            "Current access: Restricted",
            "Cached sessions and work in progress continue.",
            "Vault IDs only",
            "Save access",
            "WORKSPACE PREFERENCES (LOCAL UI STATE)",
            "SECURITY, RECOVERY & CATALOG (READ-ONLY)",
        ):
            self.assertIn(needle, spec)
        self.assertNotIn("[object Object]", spec)
        self.assertNotIn('{"', spec)
        self.assertNotIn('["', spec)

        # Verify MavenCompanion materialized GPUI spec across Tasks, Knowledge, and Inventory sections
        cp_dir = iso_home / "mods" / "maven-companion"
        (cp_dir / "main.js").rename(cp_dir / "orig_main.js")
        (cp_dir / "main.js").write_text(
            f"""
import {{ View }} from "gpui-kit";
import {{ v_flex }} from "gpui-base";
import MavenCompanion from "./orig_main.js";

const DATA = {json.dumps(captured)};

export default class CompanionSpecCheck extends View {{
  init(p, cx) {{
    this.c1 = new MavenCompanion();
    this.c1.init(p, cx);
    this.c1.explicitPropProjectId = DATA.task_target.project_id;
    this.c1.client.boundProjectId = DATA.task_target.project_id;
    this.c1.client.status = "connected";
    this.c1.projects = DATA.snapshot.projects;
    this.c1.tasks = DATA.snapshot.tasks;
    this.c1.knowledge = DATA.knowledge_list;
    this.c1.inventory = DATA.inventory_project;
    this.c1._fresh = true;
    this.c1.section = "tasks";

    this.c2 = new MavenCompanion();
    this.c2.init(p, cx);
    this.c2.explicitPropProjectId = DATA.task_target.project_id;
    this.c2.client.boundProjectId = DATA.task_target.project_id;
    this.c2.client.status = "connected";
    this.c2.projects = DATA.snapshot.projects;
    this.c2.knowledge = DATA.knowledge_list;
    this.c2._fresh = true;
    this.c2.section = "knowledge";

    this.c3 = new MavenCompanion();
    this.c3.init(p, cx);
    this.c3.explicitPropProjectId = DATA.task_target.project_id;
    this.c3.client.boundProjectId = DATA.task_target.project_id;
    this.c3.client.status = "connected";
    this.c3.projects = DATA.snapshot.projects;
    this.c3.inventory = DATA.inventory_project;
    this.c3._fresh = true;
    this.c3.section = "inventory";
  }}
  render() {{
    return v_flex().size_full()
      .child(this.c1.render())
      .child(this.c2.render())
      .child(this.c3.render());
  }}
}}
""",
            encoding="utf-8",
        )
        cp_spec = subprocess.run([herdr_bin, "check", str(cp_dir), "--print-spec"], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(cp_spec.returncode, 0, f"companion spec check failed:\n{cp_spec.stdout}\n{cp_spec.stderr}")
        for needle in (
            "COMPANION · Ops Alpha",
            "Verify transport health v2",
            "Runbook Note",
            "architecture.md",
            "coverage: complete",
        ):
            self.assertIn(needle, cp_spec.stdout)
        self.assertNotIn("[object Object]", cp_spec.stdout)
        self.assertNotIn('{"', cp_spec.stdout)
        self.assertNotIn('["', cp_spec.stdout)

        # Verify headless JS methods for machines, inventory, activity/undo, settings, reconnect, and companion tabs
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
export function agents() { return []; }
export function spaces() { return []; }
export function layout() { return {}; }
export function layoutOptions() { return {}; }
export function props() { return {}; }
export function run() {}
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
                (js_dir / "shim_kit.mjs").write_text("export class View {}\nexport function div() { return {}; }\n", encoding="utf-8")
                (js_dir / "shim_base.mjs").write_text(
                    "export function h_flex() { return {}; }\nexport function v_flex() { return {}; }\n"
                    "export const ScrollHandle = { new: () => ({}) };\nexport const Input = { new: () => ({}) };\n"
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
                (js_dir / "cp_protocol.mjs").write_text(_patch((base_mods / "maven-companion" / "protocol.js").read_text(encoding="utf-8")), encoding="utf-8")
                (js_dir / "views.mjs").write_text(_patch((base_mods / "maven-nexus" / "views.js").read_text(encoding="utf-8")), encoding="utf-8")
                (js_dir / "main.mjs").write_text(
                    _patch((base_mods / "maven-nexus" / "main.js").read_text(encoding="utf-8")).replace('from "./protocol.js"', 'from "./nx_protocol.mjs"'),
                    encoding="utf-8",
                )
                (js_dir / "companion.mjs").write_text(
                    _patch((base_mods / "maven-companion" / "main.js").read_text(encoding="utf-8")).replace('from "./protocol.js"', 'from "./cp_protocol.mjs"'),
                    encoding="utf-8",
                )
                runner = js_dir / "run_ops.mjs"
                runner.write_text(
                    f"""
import assert from "node:assert/strict";
import MavenNexus from "./main.mjs";
import MavenCompanion from "./companion.mjs";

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

nx.loadKnowledgeAndInventory(cx);
await drain();
assert.equal(nx.inventoryGlobal.unique_asset_count, 1);
assert.equal(nx.inventoryProjectView.assets.length, 1);
assert.equal(nx.knowledgeResults.length, 1);

nx.loadActivityView(cx);
await drain();
assert.ok(nx.recentChanges.length >= 3);
nx.inspectRecordHistory(projA, "task", taskA, cx);
await drain();
assert.equal(nx.recordHistory.length, 2);
nx.previewUndo({{ project_id: projA, kind: "task", id: taskA }}, nx.recordHistory[0], nx.recordHistory[1], cx);
await drain();
assert.ok(nx.undoPreview.restore.includes("state"));

nx.loadSettingsView(cx);
await drain();
assert.equal(nx.settingsData.templatesInfo.exists.layout, true);
assert.equal(nx.access.mode, "restricted");
assert.equal(nx.access.input.value(), "a".repeat(26));
const request = nx.client.request.bind(nx.client);
const writes = [];
nx.client.request = (op, args) => {{
  if (op === "secret.access.set") writes.push(args);
  return request(op, args);
}};
for (const invalid of ["", ", ", "A".repeat(26), "a".repeat(25), "0".repeat(26)]) {{
  nx.access.input._v = invalid;
  nx.saveAccess(cx);
  await drain();
  assert.match(nx.access.notice, /26-character/);
}}
assert.equal(writes.length, 0);
nx.access.input._v = ["b".repeat(26), "c".repeat(26)].join(", ") + " " + "d".repeat(26);
await nx._fetchSettingsData();
nx.saveAccess(cx);
await drain();
assert.deepEqual(nx.access.policy.vaults, ["b", "c", "d"].map(c => c.repeat(26)));
for (const mode of ["full", "disabled"]) {{
  nx.access.mode = mode;
  nx.saveAccess(cx);
  await drain();
  assert.deepEqual(await request("secret.access.get", {{}}), {{ mode, vaults: [] }});
}}
assert.equal(new Set(writes.map(w => w.request_id)).size, 3);
const full = {{ mode: "full", vaults: [] }};
const disabled = {{ mode: "disabled", vaults: [] }};
await request("secret.access.set", {{ ...full, expected: disabled, request_id: "external-full" }});
await nx._loadActivityData("settings");
assert.deepEqual(nx.access.policy, full);
nx.access.mode = "restricted";
nx.access.input._v = "e".repeat(26);
await request("secret.access.set", {{ ...disabled, expected: full, request_id: "external-disabled" }});
await nx._loadActivityData("settings");
assert.equal(nx.access.input.value(), "e".repeat(26));
nx.saveAccess(cx);
await drain();
assert.match(nx.access.notice, /changed elsewhere.*Refresh/);
assert.deepEqual(await request("secret.access.get", {{}}), disabled);
nx.loadSettingsView(cx);
await drain();
assert.deepEqual(nx.access.policy, disabled);
nx.client.request = async () => {{ throw new Error("untrusted detail"); }};
nx.access.mode = "full";
nx.saveAccess(cx);
await drain();
assert.equal(nx.access.policy.mode, "disabled");
assert.match(nx.access.notice, /Refresh/);
assert.ok(!nx.access.notice.includes("untrusted detail"));
nx.client.request = request;
nx.updateUiPreference("inboxPageSize", 25, cx);
await drain();
assert.equal(nx.inboxPageSize, 25);

nx.pingRuntime(cx);
await drain();
assert.match(String(nx.statusNotice), /ping OK/i);

const prevSess = nx.client.sessionId;
nx.reconnectNow(cx);
await drain();
assert.equal(nx.client.isConnected(), true);
assert.notEqual(nx.client.sessionId, prevSess);

// Companion tabs & quick-add task
const comp = new MavenCompanion();
comp.init({{}}, cx);
comp.explicitPropProjectId = projA;
comp.client.runtimeRoot = root;
comp.client.helperBin = helperBin;
await comp.client.rebind(projA);
await comp.client.connect();
comp.reload(cx);
await drain();
assert.ok(comp.tasks.length >= 1);
comp.newTaskTitle = "Companion added task";
comp.quickAddTask(cx);
await drain();
assert.ok(comp.tasks.some(t => t.data.title === "Companion added task"));
comp.setSection("knowledge", cx);
await drain();
assert.equal(comp.knowledge.length, 1);
comp.setSection("inventory", cx);
await drain();
assert.equal(comp.inventory.assets.length, 1);

await comp.close();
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

    def test_realistic_scale_cadence_all_10_views_and_peer_transport_progress(self) -> None:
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
export function agents() { return []; }
export function spaces() { return []; }
export function layout() { return {}; }
export function layoutOptions() { return {}; }
export function props() { return {}; }
export function run() {}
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
                (js_dir / "shim_kit.mjs").write_text("export class View {}\nexport function div() { return {}; }\n", encoding="utf-8")
                (js_dir / "shim_base.mjs").write_text(
                    "export function h_flex() { return {}; }\nexport function v_flex() { return {}; }\n"
                    "let _shId = 0;\n"
                    "export const ScrollHandle = { new: () => ({ _id: ++_shId }) };\n"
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

// Verify 10 distinct persistent ScrollHandles (one per activity)
assert.equal(ACTIVITIES.length, 10);
const initialScrollIds = Object.fromEntries(ACTIVITIES.map(a => [a.id, nx.wsScrolls[a.id]._id]));
assert.equal(new Set(Object.values(initialScrollIds)).size, 10);

// Connect ONCE (ticketFetchCount === 1)
await nx.client.connect(["projects", "tasks", "plan", "calendar", "health"]);
nx._subscribed = "today";
await nx._loadInitial(cx, {{ mode: "snapshot" }});
await drain();
assert.equal(nx.client.ticketFetchCount, 1);
assert.equal(nx.snapshotCount, 1);

// Navigate across ALL 10 views via setActivity + _tick
for (const act of ACTIVITIES) {{
  nx.setActivity(act.id, cx);
  nx._tick(cx);
  await drain();
}}
// ZERO new helper executions across all 10 view switches!
assert.equal(nx.client.ticketFetchCount, 1);
// Only views needing new visible slices triggered snapshot (today + inbox = 2 total, NOT 10!)
assert.ok(nx.snapshotCount <= 3, `Expected <=3 snapshots across 10 views, got ${{nx.snapshotCount}}`);

// ScrollHandle identities unchanged across all switches & refreshes (no synthetic scroll jump)
for (const act of ACTIVITIES) {{
  assert.equal(nx.wsScrolls[act.id]._id, initialScrollIds[act.id]);
}}

// Rapid background 'changed' events on 'projects' MUST coalesce (no per-second snapshot serialization!)
nx.setActivity("projects", cx);
nx._tick(cx);
await drain();
const snapsBeforeBurst = nx.snapshotCount;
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
console.log("CADENCE_AND_10_VIEWS_OK");
""",
                    encoding="utf-8",
                )
                c_res = subprocess.run([node_bin, str(runner)], env=os.environ.copy(), capture_output=True, text=True, timeout=25)
                self.assertEqual(c_res.returncode, 0, f"Cadence JS test failed:\nstdout={c_res.stdout}\nstderr={c_res.stderr}")
                self.assertIn("CADENCE_AND_10_VIEWS_OK", c_res.stdout)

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
  renderWorkforceView,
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
      number: i + 1,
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
      inbox,
      calendar,
      workers: [],
      health: { extensions: ["inbox", "calendar", "planning"], version: "0.2.0", services: { ui: "started", exchange: "started" }, conflicts: 0, coverage: "local_only_until_peer_receipt" },
    };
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
    this.nx.machineList = [
      { device_id: "dev-local-01", local: true, revoked: false, alias: "primary" },
      { device_id: "dev-peer-02", local: false, revoked: false, alias: "workstation-b" },
    ];
  }
  render() {
    const t = theme();
    const m = densityMetrics("comfortable");
    return v_flex().size_full()
      .child(renderTodayView(this.nx, t, m))
      .child(renderInboxView(this.nx, t, m))
      .child(renderCalendarView(this.nx, t, m))
      .child(renderProjectsView(this.nx, t, m))
      .child(renderKnowledgeView(this.nx, t, m))
      .child(renderWorkforceView(this.nx, t, m, []))
      .child(renderMachinesView(this.nx, t, m))
      .child(renderActivityView(this.nx, t, m))
      .child(renderHealthView(this.nx, t, m))
      .child(renderSettingsView(this.nx, t, m, { density: "comfortable", nexus_panel: "side", sidebar_button: "rail" }));
  }
}
""",
            encoding="utf-8",
        )
        t0 = time.monotonic()
        spec_res = subprocess.run([herdr_bin, "check", str(nx_dir), "--print-spec"], env=env, capture_output=True, text=True, timeout=20)
        elapsed = time.monotonic() - t0
        self.assertEqual(spec_res.returncode, 0, f"Scale GPUI spec check failed ({elapsed:.2f}s):\n{spec_res.stdout}\n{spec_res.stderr}")
        spec = spec_res.stdout
        # Bounded pagination: 3014 tasks & 2564 plan blocks render ONLY their current page (NOT row 3014 / block 2564!)
        self.assertIn("Showing 1–50 of 3014 tasks (Page 1 of 61)", spec)
        self.assertIn("Showing 1–15 of 2564 plan blocks (Page 1 of 171)", spec)
        self.assertNotIn("Realistic Task 3014", spec)
        self.assertNotIn("Plan Block 2564", spec)
        # Peer integrity & route progress fields wired cleanly
        for needle in (
            "LOCAL REVISION INTEGRITY",
            "INTEGRITY: CHECKING",
            "Checked: 2048 / seq 5000",
            "herdr · sender",
            "herdr · receiver",
            "wake: herdr-signed-opaque-v1",
            "Progress [████████░░] 80% · sent 80 · remaining 20 · complete: no",
            "FAILURES (2)",
            "Route error: Check Herdr connection, reviewed pair and network authority",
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
export function agents() { return []; }
export function spaces() { return []; }
export function layout() { return {}; }
export function layoutOptions() { return {}; }
export function props() { return {}; }
export function run() {}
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
                (js_dir / "shim_kit.mjs").write_text("export class View {}\nexport function div() { return {}; }\n", encoding="utf-8")
                (js_dir / "shim_base.mjs").write_text(
                    "export function h_flex() { return {}; }\nexport function v_flex() { return {}; }\n"
                    "export const ScrollHandle = { new: () => ({}) };\nexport const Input = { new: () => ({}) };\n"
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
                (js_dir / "cp_protocol.mjs").write_text(_patch_mod((base_mods / "maven-companion" / "protocol.js").read_text(encoding="utf-8")), encoding="utf-8")
                (js_dir / "views.mjs").write_text(_patch_mod((base_mods / "maven-nexus" / "views.js").read_text(encoding="utf-8")), encoding="utf-8")
                (js_dir / "main.mjs").write_text(
                    _patch_mod((base_mods / "maven-nexus" / "main.js").read_text(encoding="utf-8")).replace('from "./protocol.js"', 'from "./nx_protocol.mjs"'),
                    encoding="utf-8",
                )
                (js_dir / "companion.mjs").write_text(
                    _patch_mod((base_mods / "maven-companion" / "main.js").read_text(encoding="utf-8")).replace('from "./protocol.js"', 'from "./cp_protocol.mjs"'),
                    encoding="utf-8",
                )
                runner = js_dir / "run_gpui_timer_test.mjs"
                runner.write_text(
                    f"""
import assert from "node:assert/strict";
import MavenNexus from "./main.mjs";
import MavenCompanion from "./companion.mjs";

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

// 1. Both Nexus and Companion connect + subscribe + RPC under throwing setTimeout/clearTimeout stub
const nx = new MavenNexus();
nx.init({{}}, cx);
nx.client.runtimeRoot = root;
nx.client.helperBin = helperBin;
await nx.client.connect(["projects", "tasks", "health"]);
assert.equal(nx.client.isConnected(), true);
const snap = await nx.client.request("view.snapshot", {{ visible: [] }});
assert.equal(snap.projects.length, 1);

const comp = new MavenCompanion();
comp.init({{}}, cx);
comp.explicitPropProjectId = projA;
comp.client.runtimeRoot = root;
comp.client.helperBin = helperBin;
await comp.client.rebind(projA);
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


if __name__ == "__main__":
    unittest.main()
